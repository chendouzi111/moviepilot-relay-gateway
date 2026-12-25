"""
MoviePilot Relay Gateway (Phase 1 MVP)

- Single shared WeChat mini program backend
- OpenID-bound sites: a site is only visible to the WeChat users who paired it
- End-to-end encrypted relay: Gateway only sees {site_id, device_id, box(base64)}
- Pairing: plugin page asks Gateway for a QR token; mini program scans it
- Connector: NAS plugin dials outbound WebSocket; Gateway multiplexes requests/SSE

The Gateway never sees MP credentials, JWTs, chat text, subscriptions or notifications.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple

import httpx
import qrcode
import qrcode.image.svg
from fastapi import FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from nacl.secret import SecretBox

DB_PATH = os.environ.get("RELAY_DB", os.path.join(os.path.dirname(__file__), "relay.db"))
WX_APPID = os.environ.get("RELAY_WX_APPID", "")
WX_SECRET = os.environ.get("RELAY_WX_SECRET", "")
WX_TEMPLATE_ID = os.environ.get("RELAY_WX_TEMPLATE_ID", "").strip()
WX_STATE = os.environ.get("RELAY_WX_STATE", "trial").strip() or "trial"
WX_MOCK = os.environ.get("RELAY_WX_MOCK", "0") in ("1", "true", "yes")
PUBLIC_BASE_URL = os.environ.get("RELAY_PUBLIC_BASE_URL", "https://relay.example.com")
NEW_SITE_AUTH_DEFAULT = os.environ.get("RELAY_NEW_SITE_AUTH_DEFAULT", "pending").strip() or "pending"
SESSION_TTL = int(os.environ.get("RELAY_SESSION_TTL", str(30 * 24 * 3600)))
PAIR_TTL = int(os.environ.get("RELAY_PAIR_TTL", "120"))
REQ_TIMEOUT = float(os.environ.get("RELAY_REQ_TIMEOUT", "90"))
ADMIN_PASSWORD = os.environ.get("RELAY_ADMIN_PASSWORD", "")
ADMIN_USERNAME = os.environ.get("RELAY_ADMIN_USERNAME", "admin").strip() or "admin"
ADMIN_COOKIE_SECURE = os.environ.get("RELAY_COOKIE_SECURE", "1") not in ("0", "false", "no")
HUB_ENABLED_ENV = os.environ.get("RELAY_HUB_ENABLED", "0") in ("1", "true", "yes")
HUB_URL_ENV = os.environ.get("RELAY_HUB_URL", "").strip().rstrip("/")
HUB_GATEWAY_ID_ENV = os.environ.get("RELAY_HUB_GATEWAY_ID", "").strip()
HUB_GATEWAY_SECRET_ENV = os.environ.get("RELAY_HUB_GATEWAY_SECRET", "").strip()
LABEL = "MoviePilot Relay"
MASTER_KEY_FILE = os.environ.get("RELAY_MASTER_KEY_FILE", os.path.join(os.path.dirname(DB_PATH), "master.key"))
_MASTER_KEY: Optional[bytes] = None
_WX_TOKENS: Dict[str, Tuple[str, float]] = {}
_ADMIN_FAILS: Dict[str, Tuple[int, float]] = {}

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None

# Runtime state (per process)
sites_ws: Dict[str, WebSocket] = {}
sites_ws_lock: Dict[str, asyncio.Lock] = {}
pending_req: Dict[str, asyncio.Future] = {}
pending_pair: Dict[str, asyncio.Future] = {}
stream_queues: Dict[str, asyncio.Queue] = {}


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
    return _conn


def _master_key() -> bytes:
    global _MASTER_KEY
    if _MASTER_KEY is not None:
        return _MASTER_KEY
    env = os.environ.get("RELAY_MASTER_KEY", "").strip()
    if env:
        _MASTER_KEY = base64.b64decode(env)
        return _MASTER_KEY
    try:
        with open(MASTER_KEY_FILE, "r") as f:
            _MASTER_KEY = base64.b64decode(f.read().strip())
            return _MASTER_KEY
    except Exception:
        pass
    key = secrets.token_bytes(32)
    try:
        os.makedirs(os.path.dirname(MASTER_KEY_FILE), exist_ok=True)
        fd = os.open(MASTER_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(base64.b64encode(key).decode("ascii"))
    except Exception:
        pass
    _MASTER_KEY = key
    return key


def enc_secret(text: str) -> str:
    if not text:
        return ""
    box = SecretBox(_master_key())
    return base64.b64encode(box.encrypt(text.encode("utf-8"))).decode("ascii")


def dec_secret(blob: str) -> str:
    if not blob:
        return ""
    try:
        return SecretBox(_master_key()).decrypt(base64.b64decode(blob)).decode("utf-8")
    except Exception:
        return ""


def _pbkdf_scrypt(password: str, salt: bytes, n: int = 32768, r: int = 8, p: int = 1) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=64 * 1024 * 1024)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _pbkdf_scrypt(password, salt)
    return "scrypt$32768$8$1$%s$%s" % (
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n_s, r_s, p_s, salt_b64, digest_b64 = stored.split("$", 5)
        if algo != "scrypt":
            return False
        digest = _pbkdf_scrypt(password, base64.b64decode(salt_b64), int(n_s), int(r_s), int(p_s))
        return hmac.compare_digest(digest, base64.b64decode(digest_b64))
    except Exception:
        return False


def _add_col(db: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]
    if col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def setting_get(key: str, default: str = "") -> str:
    row = db_row("SELECT value, encrypted FROM settings WHERE key=?", (key,))
    if not row:
        return default
    return dec_secret(row["value"]) if row["encrypted"] else str(row["value"] or "")


def setting_set(key: str, value: str, encrypted: bool = False) -> None:
    stored = enc_secret(value) if encrypted else value
    db_run(
        "INSERT INTO settings(key, value, encrypted, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, encrypted=excluded.encrypted, updated_at=excluded.updated_at",
        (key, stored, 1 if encrypted else 0, time.time()),
    )


def setting_del(key: str) -> None:
    db_run("DELETE FROM settings WHERE key=?", (key,))


def audit(actor: str, action: str, detail: Any = "") -> None:
    try:
        db_run(
            "INSERT INTO admin_audit(ts, actor, action, detail) VALUES(?,?,?,?)",
            (time.time(), actor, action, json.dumps(detail, ensure_ascii=False)[:2000] if not isinstance(detail, str) else detail[:2000]),
        )
    except Exception:
        pass


def init_db() -> None:
    with _lock:
        db = _db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sites(
                site_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                secret_hash TEXT NOT NULL,
                pubkey TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_seen REAL
            );
            CREATE TABLE IF NOT EXISTS sessions(
                token_hash TEXT PRIMARY KEY,
                openid TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memberships(
                openid TEXT NOT NULL,
                site_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                created_at REAL NOT NULL,
                PRIMARY KEY(openid, site_id)
            );
            CREATE TABLE IF NOT EXISTS devices(
                device_id TEXT PRIMARY KEY,
                site_id TEXT NOT NULL,
                openid TEXT NOT NULL,
                pubkey TEXT NOT NULL,
                created_at REAL NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pair_tokens(
                token_hash TEXT PRIMARY KEY,
                site_id TEXT NOT NULL,
                expires_at REAL NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                encrypted INTEGER NOT NULL DEFAULT 0,
                updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS admin_audit(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS subject_aliases(
                legacy_openid TEXT PRIMARY KEY,
                uid TEXT NOT NULL,
                migrated_at REAL NOT NULL
            );
            """
        )
        for col, decl in [
            ("max_openids", "INTEGER NOT NULL DEFAULT 1"),
            ("custom_wx_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("wx_appid", "TEXT NOT NULL DEFAULT ''"),
            ("wx_secret_enc", "TEXT NOT NULL DEFAULT ''"),
            ("wx_template_id", "TEXT NOT NULL DEFAULT ''"),
            ("wx_state", "TEXT NOT NULL DEFAULT 'trial'"),
            ("default_auth", "TEXT NOT NULL DEFAULT 'approved'"),
            ("site_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("mp_plugin_id", "TEXT NOT NULL DEFAULT 'AgentTrustRelay'"),
            ("bind_code", "TEXT NOT NULL DEFAULT ''"),
        ]:
            _add_col(db, "sites", col, decl)
        _add_col(db, "memberships", "auth_status", "TEXT NOT NULL DEFAULT 'inherit'")
        _add_col(db, "memberships", "wx_name", "TEXT NOT NULL DEFAULT ''")
        # migrate env defaults into encrypted settings once
        defaults = {
            "wx_appid": (WX_APPID, False),
            "wx_appsecret": (WX_SECRET, True),
            "wx_template_id": (WX_TEMPLATE_ID, False),
            "wx_state": (WX_STATE, False),
            "public_base_url": (PUBLIC_BASE_URL, False),
            "new_site_auth": (NEW_SITE_AUTH_DEFAULT if NEW_SITE_AUTH_DEFAULT in ("pending", "approved") else "pending", False),
        }
        for key, (value, encrypted) in defaults.items():
            if not db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone() and value:
                setting_set(key, value, encrypted=encrypted)
        # bootstrap admin account from env only once; afterwards DB hash is authoritative
        if not db.execute("SELECT 1 FROM settings WHERE key='admin_password_hash'").fetchone() and ADMIN_PASSWORD:
            setting_set("admin_username", ADMIN_USERNAME)
            setting_set("admin_password_hash", hash_password(ADMIN_PASSWORD))
        # existing sites from pre-auth versions stay usable
        db.execute("UPDATE sites SET default_auth='approved' WHERE default_auth IS NULL OR default_auth=''")


def db_row(sql: str, params: Tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
    with _lock:
        return _db().execute(sql, params).fetchone()


def db_all(sql: str, params: Tuple[Any, ...] = ()):
    with _lock:
        return _db().execute(sql, params).fetchall()


def db_run(sql: str, params: Tuple[Any, ...] = ()) -> None:
    with _lock:
        _db().execute(sql, params)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def confirm_code_of(token: str, site_id: str) -> str:
    """Per-pairing random confirmation code derived from the one-time token."""
    digest = hashlib.sha256(f"{token}:{site_id}".encode("utf-8")).hexdigest().upper()[:8]
    return digest[:4] + "-" + digest[4:]


def fingerprint_of(pubkey_b64: str) -> str:
    """Short human-readable fingerprint of the NAS public key (SHA-256, 4 bytes)."""
    raw = base64.b64decode(pubkey_b64)
    digest = hashlib.sha256(raw).hexdigest().upper()[:8]
    return digest[:4] + "-" + digest[4:]


def get_openid(authorization: Optional[str]) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="unauthorized")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="unauthorized")
    row = db_row("SELECT openid, expires_at FROM sessions WHERE token_hash=?", (sha256_hex(token),))
    if not row or row["expires_at"] < time.time():
        raise HTTPException(status_code=401, detail="session expired")
    return str(row["openid"])


def new_session(openid: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db_run(
        "INSERT INTO sessions(token_hash, openid, created_at, expires_at) VALUES(?,?,?,?)",
        (sha256_hex(token), openid, now, now + SESSION_TTL),
    )
    return token


def site_public_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "site_id": row["site_id"],
        "name": row["name"],
        "pubkey": row["pubkey"],
        "fingerprint": row["fingerprint"],
        "online": row["site_id"] in sites_ws,
    }


def wx_default_config() -> Dict[str, str]:
    # 服务端 env 中是部署者自己的默认小程序；管理页填写的新值写入 *_override 覆盖它
    return {
        "appid": setting_get("wx_appid_override", WX_APPID).strip(),
        "secret": setting_get("wx_appsecret_override", WX_SECRET).strip(),
        "template_id": setting_get("wx_template_id_override", WX_TEMPLATE_ID).strip(),
        "state": setting_get("wx_state", WX_STATE).strip() or "formal",
        "public_base_url": setting_get("public_base_url_override", PUBLIC_BASE_URL).strip().rstrip("/"),
    }


def hub_config() -> Dict[str, Any]:
    """返回当前 Hub 配置。env 非空时以 env（全能版插件配置）为准，否则读管理页设置。"""
    env_used = bool(HUB_ENABLED_ENV or HUB_URL_ENV or HUB_GATEWAY_ID_ENV or HUB_GATEWAY_SECRET_ENV)
    if env_used:
        return {
            "enabled": HUB_ENABLED_ENV,
            "url": HUB_URL_ENV,
            "gateway_id": HUB_GATEWAY_ID_ENV,
            "secret": HUB_GATEWAY_SECRET_ENV,
        }
    return {
        "enabled": setting_get("hub_enabled", "0") in ("1", "true", "yes"),
        "url": setting_get("hub_url", "").strip().rstrip("/"),
        "gateway_id": setting_get("hub_gateway_id", "").strip(),
        "secret": dec_secret(setting_get("hub_gateway_secret_enc", "")).strip(),
    }


def hub_ready(cfg: Optional[Dict[str, Any]] = None) -> bool:
    cfg = cfg or hub_config()
    return bool(cfg.get("enabled") and cfg.get("url") and cfg.get("gateway_id") and cfg.get("secret"))


def _hub_signature(secret: str, method: str, path: str, timestamp: str, body: bytes) -> str:
    key = sha256_hex(secret)
    canonical = f"{method.upper()}\n{path}\n{timestamp}\n".encode("utf-8") + body
    return hmac.new(key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


async def hub_request(method: str, path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 12.0) -> Dict[str, Any]:
    cfg = hub_config()
    if not hub_ready(cfg):
        raise HTTPException(status_code=503, detail="中心服务未配置")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    ts = str(int(time.time()))
    headers = {
        "X-Hub-Gateway-Id": cfg["gateway_id"],
        "X-Hub-Timestamp": ts,
        "X-Hub-Signature": _hub_signature(cfg["secret"], method, path, ts, body),
        "Content-Type": "application/json",
    }
    url = cfg["url"].rstrip("/") + path
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.request(method, url, content=body if payload is not None else None, headers=headers)
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"中心服务不可达：{error}") from error
    try:
        data = resp.json()
    except Exception:
        data = {}
    if resp.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
        raise HTTPException(status_code=resp.status_code if resp.status_code < 500 else 502, detail=str(detail or f"中心服务错误 {resp.status_code}"))
    return data if isinstance(data, dict) else {"success": True, "data": data}


async def hub_exchange_uid(code: str) -> str:
    """用 wx.login code 通过 Hub 换 uid；旧 openid 迁移功能已移除。"""
    cfg = hub_config()
    result = await hub_request("POST", "/api/hub/v1/auth/exchange", {"code": code})
    data = result.get("data") or {}
    uid = str(data.get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=502, detail="中心服务未返回用户标识")
    return uid



def site_wx_config(row: sqlite3.Row) -> Tuple[Dict[str, str], bool]:
    # 自定义小程序统一通过管理页覆盖全局默认配置，不再按站点单独配置
    return wx_default_config(), False


def config_for_appid(appid: Optional[str]) -> Tuple[Dict[str, str], Optional[sqlite3.Row]]:
    appid = str(appid or "").strip()
    default = wx_default_config()
    if appid and default["appid"] and appid != default["appid"]:
        raise HTTPException(status_code=401, detail="unknown miniapp appid")
    return default, None


def wx_authorized(openid: str, row: sqlite3.Row) -> bool:
    if not int(row["site_enabled"] or 1):
        return False
    m = db_row("SELECT auth_status FROM memberships WHERE openid=? AND site_id=?", (openid, row["site_id"]))
    status = str(m["auth_status"] or "inherit") if m else "inherit"
    if status == "denied":
        return False
    da = str(row["default_auth"] or "pending")
    if da == "denied":
        return False
    if da == "approved":
        return True
    return status == "approved"


async def wx_code_to_openid(code: str, appid: Optional[str] = None, secret: Optional[str] = None) -> str:
    if WX_MOCK:
        return "mock_" + sha256_hex(code)[:20]
    cfg = wx_default_config() if not appid else {"appid": appid, "secret": secret or ""}
    if not cfg["appid"] or not cfg["secret"]:
        raise HTTPException(status_code=503, detail="wechat appid/secret not configured")
    url = "https://api.weixin.qq.com/sns/jscode2session"
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        resp = await client.get(
            url,
            params={
                "appid": cfg["appid"],
                "secret": cfg["secret"],
                "js_code": code,
                "grant_type": "authorization_code",
            },
        )
    data = resp.json()
    if not data.get("openid"):
        raise HTTPException(status_code=401, detail="wechat login failed: %s" % data.get("errcode"))
    return str(data["openid"])


async def wx_access_token(appid: str, secret: str, force: bool = False) -> str:
    """获取并缓存小程序 access_token（按 AppID 分开缓存）。"""
    now = time.time()
    cached = _WX_TOKENS.get(appid)
    if cached and not force and cached[1] > now + 60:
        return cached[0]
    if not appid or not secret:
        raise HTTPException(status_code=503, detail="wechat appid/secret not configured")
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        resp = await client.get(
            "https://api.weixin.qq.com/cgi-bin/token",
            params={"grant_type": "client_credential", "appid": appid, "secret": secret},
        )
    data = resp.json()
    token = str(data.get("access_token") or "")
    if not token:
        raise HTTPException(status_code=502, detail="get access_token failed: %s %s" % (data.get("errcode"), data.get("errmsg")))
    _WX_TOKENS[appid] = (token, now + int(data.get("expires_in") or 7200))
    return token


def auth_site(x_site_id: Optional[str], x_site_secret: Optional[str]) -> sqlite3.Row:
    if not x_site_id or not x_site_secret:
        raise HTTPException(status_code=401, detail="missing site credentials")
    row = db_row("SELECT * FROM sites WHERE site_id=?", (x_site_id,))
    if not row or row["secret_hash"] != sha256_hex(x_site_secret):
        raise HTTPException(status_code=401, detail="invalid site credentials")
    return row


def make_qr_data_uri(payload: str) -> str:
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    raw = img.to_string()
    return "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title=LABEL, lifespan=lifespan)


@app.get("/api/relay/healthz")
async def healthz():
    return {"ok": True, "sites_online": len(sites_ws)}


@app.post("/api/relay/auth/wx")
async def auth_wx(payload: Dict[str, Any]):
    code = str(payload.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="missing code")
    hcfg = hub_config()
    if hub_ready(hcfg):
        openid = await hub_exchange_uid(code)
    else:
        cfg, _ = config_for_appid(payload.get("appid"))
        openid = await wx_code_to_openid(code, cfg.get("appid"), cfg.get("secret"))
    token = new_session(openid)
    rows = db_all(
        """
        SELECT s.*, d.device_id, d.pubkey AS device_pubkey, m.role, m.auth_status
        FROM devices d
        JOIN sites s ON s.site_id = d.site_id
        JOIN memberships m ON m.openid = d.openid AND m.site_id = d.site_id
        WHERE d.openid = ? AND d.revoked = 0
        ORDER BY d.created_at ASC
        """,
        (openid,),
    )
    visible = [r for r in rows if wx_authorized(openid, r)]
    if rows and not visible:
        raise HTTPException(status_code=403, detail="未授权使用默认小程序配置，请联系管理员")
    sites = [
        {
            "site_id": r["site_id"],
            "name": r["name"],
            "pubkey": r["pubkey"],
            "fingerprint": r["fingerprint"],
            "device_id": r["device_id"],
            "device_pubkey": r["device_pubkey"],
            "role": r["role"],
            "plugin_id": (r["mp_plugin_id"] if "mp_plugin_id" in r.keys() else "") or "AgentTrustRelay",
            "bind_code": (r["bind_code"] if "bind_code" in r.keys() else "") or "",
            "online": r["site_id"] in sites_ws,
        }
        for r in visible
    ]
    return {"success": True, "data": {"token": token, "sites": sites}}


@app.get("/api/relay/sites")
async def list_sites(authorization: str = Header(None)):
    openid = get_openid(authorization)
    rows = db_all(
        """
        SELECT s.*, d.device_id, d.pubkey AS device_pubkey, m.role, m.auth_status
        FROM devices d
        JOIN sites s ON s.site_id = d.site_id
        JOIN memberships m ON m.openid = d.openid AND m.site_id = d.site_id
        WHERE d.openid = ? AND d.revoked = 0
        ORDER BY d.created_at ASC
        """,
        (openid,),
    )
    sites = [
        {
            "site_id": r["site_id"],
            "name": r["name"],
            "pubkey": r["pubkey"],
            "fingerprint": r["fingerprint"],
            "device_id": r["device_id"],
            "device_pubkey": r["device_pubkey"],
            "role": r["role"],
            "plugin_id": (r["mp_plugin_id"] if "mp_plugin_id" in r.keys() else "") or "AgentTrustRelay",
            "bind_code": (r["bind_code"] if "bind_code" in r.keys() else "") or "",
            "online": r["site_id"] in sites_ws,
        }
        for r in rows if wx_authorized(openid, r)
    ]
    return {"success": True, "data": {"sites": sites}}


@app.get("/api/relay/wx/config")
async def wx_config(
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """插件查询当前站点使用的微信推送配置是否就绪（不返回任何密钥）。"""
    row = auth_site(x_site_id, x_site_secret)
    hcfg = hub_config()
    if hub_ready(hcfg):
        try:
            hc = await hub_request("GET", "/api/hub/v1/config", timeout=6)
            hd = hc.get("data") or {}
            return {
                "success": True,
                "data": {
                    "ready": bool(hd.get("ready")),
                    "state": hd.get("state") if hd.get("state") in ("developer", "trial", "formal") else "trial",
                    "custom": False,
                    "hub": True,
                },
            }
        except Exception:
            return {"success": True, "data": {"ready": False, "state": "trial", "custom": False, "hub": True}}
    cfg, is_custom = site_wx_config(row)
    return {
        "success": True,
        "data": {
            "ready": bool(cfg["appid"] and cfg["secret"] and cfg["template_id"]),
            "state": cfg["state"] if cfg["state"] in ("developer", "trial", "formal") else "trial",
            "custom": is_custom,
            "hub": False,
        },
    }


@app.post("/api/relay/wx/bind")
async def wx_bind(
    payload: Dict[str, Any],
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """插件代用户用 wx.login code 换 openid；AppID/AppSecret 不离开 Gateway。"""
    row = auth_site(x_site_id, x_site_secret)
    code = str(payload.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="missing code")
    hcfg = hub_config()
    if hub_ready(hcfg):
        uid = await hub_exchange_uid(code)
        return {"success": True, "data": {"uid": uid, "openid": uid}}
    cfg, _ = site_wx_config(row)
    openid = await wx_code_to_openid(code, cfg.get("appid"), cfg.get("secret"))
    return {"success": True, "data": {"openid": openid}}



@app.get("/api/relay/wx/quota")
async def wx_quota_get(
    uid: str = "",
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """插件查询某用户在当前网关的可用订阅次数（Hub 模式走中心配额）。"""
    auth_site(x_site_id, x_site_secret)
    uid = str(uid or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail="missing uid")
    hcfg = hub_config()
    if not hub_ready(hcfg):
        return {"success": True, "data": {"hub": False, "available": None}}
    result = await hub_request("GET", f"/api/hub/v1/quota?uid={urllib.parse.quote(uid)}", timeout=8)
    data = dict(result.get("data") or {})
    data["hub"] = True
    return {"success": True, "data": data}


@app.post("/api/relay/wx/quota")
async def wx_quota_grant(
    payload: Dict[str, Any],
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """小程序订阅授权成功后，插件上报次数，Hub 模式转给中心记账。"""
    auth_site(x_site_id, x_site_secret)
    uid = str(payload.get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail="missing uid")
    hcfg = hub_config()
    if not hub_ready(hcfg):
        return {"success": True, "data": {"hub": False}}
    body = {
        "uid": uid,
        "count": payload.get("count") or 1,
        "event_id": str(payload.get("event_id") or "").strip(),
    }
    result = await hub_request("POST", "/api/hub/v1/quota/grant", body, timeout=8)
    data = dict(result.get("data") or {})
    data["hub"] = True
    return {"success": True, "data": data}


@app.post("/api/relay/wx/subscribe/send")
async def wx_subscribe_send(
    payload: Dict[str, Any],
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """插件请求发送微信订阅消息；模板 ID、跳转版本、access_token 都由 Gateway 管理。"""
    site = auth_site(x_site_id, x_site_secret)
    openid = str(payload.get("uid") or payload.get("openid") or "").strip()
    data = payload.get("data")
    if not openid or not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="missing uid or data")
    if len(json.dumps(data, ensure_ascii=False)) > 4096:
        raise HTTPException(status_code=413, detail="subscribe data too large")
    hcfg = hub_config()
    if hub_ready(hcfg):
        result = await hub_request(
            "POST",
            "/api/hub/v1/push/subscribe",
            {"uid": openid, "site_id": site["site_id"], "site_name": site["name"], "data": data},
            timeout=15,
        )
        return {"success": True, "data": result.get("data") or {}}
    cfg, _ = site_wx_config(site)
    if not (cfg["appid"] and cfg["secret"] and cfg["template_id"]):
        raise HTTPException(status_code=503, detail="wechat subscribe not configured")
    body = {
        "touser": openid,
        "template_id": cfg["template_id"],
        "page": "pages/chat/chat",
        "lang": "zh_CN",
        "data": data,
    }
    last = {"errcode": -1, "errmsg": ""}
    for attempt in range(2):
        token = await wx_access_token(cfg["appid"], cfg["secret"], force=attempt == 1)
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                resp = await client.post(
                    "https://api.weixin.qq.com/cgi-bin/message/subscribe/send",
                    params={"access_token": token},
                    json=body,
                )
            result = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"wechat api error: {exc}")
        code = int(result.get("errcode") or 0)
        last = {"errcode": code, "errmsg": str(result.get("errmsg") or "")}
        if code in (40001, 42001) and attempt == 0:
            continue
        return {"success": True, "data": last}
    return {"success": True, "data": last}


@app.post("/api/relay/site/unbind")
async def site_unbind(payload: Dict[str, Any], authorization: Optional[str] = Header(None)):
    """小程序解绑当前微信号下的某个 NAS：撤销网关绑定并通知 Connector 移除设备公钥。"""
    openid = get_openid(authorization)
    site_id = str(payload.get("site_id") or "").strip()
    if not site_id:
        raise HTTPException(status_code=400, detail="missing site_id")
    with _lock:
        db = _db()
        rows = db.execute(
            "SELECT device_id FROM devices WHERE openid=? AND site_id=? AND revoked=0",
            (openid, site_id),
        ).fetchall()
        device_ids = [r["device_id"] for r in rows]
        db.execute("DELETE FROM devices WHERE openid=? AND site_id=?", (openid, site_id))
        db.execute("DELETE FROM memberships WHERE openid=? AND site_id=?", (openid, site_id))
    if site_id in sites_ws:
        for device_id in device_ids:
            try:
                await ws_send(site_id, {"type": "unpair_device", "device_id": device_id})
            except Exception:  # noqa: BLE001
                pass
    return {
        "success": True,
        "data": {"site_id": site_id, "removed_devices": len(device_ids)},
    }


@app.get("/api/relay/site/members")
async def site_members(
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """插件查询本站点已绑定的微信用户列表（站点凭据鉴权）。"""
    row = auth_site(x_site_id, x_site_secret)
    rows = db_all(
        """
        SELECT m.openid, m.role, m.auth_status, m.created_at,
               (SELECT COUNT(*) FROM devices d
                WHERE d.openid = m.openid AND d.site_id = m.site_id AND d.revoked = 0) AS devices
        FROM memberships m
        WHERE m.site_id = ?
        ORDER BY m.created_at ASC
        """,
        (x_site_id,),
    )
    return {
        "success": True,
        "data": {
            "site_id": row["site_id"],
            "site_name": row["name"],
            "max_openids": int(row["max_openids"] or 1),
            "members": [
                {
                    "openid": m["openid"],
                    "uid": m["openid"],
                    "role": m["role"],
                    "auth_status": m["auth_status"] or "inherit",
                    "devices": int(m["devices"] or 0),
                    "created_at": m["created_at"],
                }
                for m in rows
            ],
        },
    }


@app.post("/api/relay/site/pair/create")
async def site_pair_create(
    x_site_id: Optional[str] = Header(None),
    x_site_secret: Optional[str] = Header(None),
):
    """Called by the NAS plugin backend (site credentials) to mint one pairing token + QR."""
    if not x_site_id or not x_site_secret:
        raise HTTPException(status_code=401, detail="missing site credentials")
    row = db_row("SELECT * FROM sites WHERE site_id=?", (x_site_id,))
    if not row or row["secret_hash"] != sha256_hex(x_site_secret):
        raise HTTPException(status_code=401, detail="invalid site credentials")
    if not int(row["site_enabled"] or 1):
        raise HTTPException(status_code=403, detail="站点已被管理员禁用")
    site_name = str(row["name"] or "").strip()
    if not site_name:
        raise HTTPException(status_code=400, detail="站点名称不能为空")
    dup = db_row("SELECT site_id FROM sites WHERE lower(name)=lower(?) AND site_id<>?", (site_name, x_site_id))
    if dup:
        raise HTTPException(status_code=409, detail="站点名称已被其他站点使用，请修改站点名称")
    if str(row["default_auth"] or "pending") != "approved":
        raise HTTPException(status_code=403, detail="站点尚未获得授权，请联系管理员")
    if x_site_id not in sites_ws:
        raise HTTPException(status_code=503, detail="connector offline")
    token = secrets.token_urlsafe(16)
    # 每次绑定二维码都附带一个新的随机安全码（不随站点固定），
    # 用于扫码后与插件页面对照，防止别人伪造二维码把你绑到他的站点。
    # 安全码由 token 的 SHA-256 前 8 位十六进制生成（4-4 分组），
    # 插件和网关用同一个 token 可各自算出相同的安全码；token 一次性、120 秒过期。
    confirm_code = confirm_code_of(token, x_site_id)
    now = time.time()
    db_run(
        "INSERT INTO pair_tokens(token_hash, site_id, expires_at, used, created_at) VALUES(?,?,?,0,?)",
        (sha256_hex(token), x_site_id, now + PAIR_TTL, now),
    )
    payload = json.dumps({"v": 1, "u": wx_default_config()["public_base_url"], "s": x_site_id, "t": token}, separators=(",", ":"))
    return {
        "success": True,
        "data": {
            "token": token,
            "expires_in": PAIR_TTL,
            "fingerprint": row["fingerprint"],
            "confirm_code": confirm_code,
            "site_id": x_site_id,
            "site_name": row["name"],
            "qr_payload": payload,
            "qr_data_uri": make_qr_data_uri(payload),
        },
    }


@app.post("/api/relay/pair/info")
async def pair_info(payload: Dict[str, Any], authorization: Optional[str] = Header(None)):
    get_openid(authorization)
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="missing token")
    pt = db_row("SELECT * FROM pair_tokens WHERE token_hash=?", (sha256_hex(token),))
    now = time.time()
    if not pt or pt["used"] or pt["expires_at"] < now:
        raise HTTPException(status_code=410, detail="pair token expired or used")
    site = db_row("SELECT * FROM sites WHERE site_id=?", (pt["site_id"],))
    if not site:
        raise HTTPException(status_code=404, detail="site not found")
    return {
        "success": True,
        "data": {
            "site_id": site["site_id"],
            "name": site["name"],
            "pubkey": site["pubkey"],
            "fingerprint": site["fingerprint"],
            "confirm_code": confirm_code_of(token, site["site_id"]),
            "expires_in": int(max(0, pt["expires_at"] - now)),
            "online": site["site_id"] in sites_ws,
        },
    }


async def ws_send(site_id: str, message: Dict[str, Any]) -> None:
    ws = sites_ws.get(site_id)
    if ws is None:
        raise HTTPException(status_code=503, detail="connector offline")
    lock = sites_ws_lock.setdefault(site_id, asyncio.Lock())
    async with lock:
        await ws.send_text(json.dumps(message, separators=(",", ":")))


@app.post("/api/relay/pair/complete")
async def pair_complete(payload: Dict[str, Any], authorization: Optional[str] = Header(None)):
    openid = get_openid(authorization)
    token = str(payload.get("token") or "").strip()
    device_id = str(payload.get("device_id") or "").strip()
    device_pubkey = str(payload.get("device_pubkey") or "").strip()
    if not token or not device_id or not device_pubkey:
        raise HTTPException(status_code=400, detail="missing fields")
    if not (8 <= len(device_id) <= 64) or not all(c.isalnum() or c in "-_" for c in device_id):
        raise HTTPException(status_code=400, detail="invalid device_id")
    try:
        raw_pub = base64.b64decode(device_pubkey)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid device_pubkey")
    if len(raw_pub) != 32:
        raise HTTPException(status_code=400, detail="invalid device_pubkey size")
    now = time.time()
    with _lock:
        db = _db()
        pt = db.execute("SELECT * FROM pair_tokens WHERE token_hash=?", (sha256_hex(token),)).fetchone()
        if not pt or pt["used"] or pt["expires_at"] < now:
            raise HTTPException(status_code=410, detail="pair token expired or used")
        site_id = pt["site_id"]
        if site_id not in sites_ws:
            raise HTTPException(status_code=503, detail="connector offline")
        site_row = db.execute("SELECT * FROM sites WHERE site_id=?", (site_id,)).fetchone()
        if not site_row or not int(site_row["site_enabled"] or 1):
            raise HTTPException(status_code=403, detail="站点已被管理员禁用")
        existing_member = db.execute("SELECT * FROM memberships WHERE openid=? AND site_id=?", (openid, site_id)).fetchone()
        # 站点授权 / openid 授权校验
        m_status = str(existing_member["auth_status"] or "inherit") if existing_member else "inherit"
        if m_status == "denied":
            raise HTTPException(status_code=403, detail="该微信用户已被管理员禁止访问此站点")
        if str(site_row["default_auth"] or "pending") != "approved" and m_status != "approved":
            raise HTTPException(status_code=403, detail="该站点尚未获得授权，请联系管理员")
        # 每站点绑定用户数上限
        if not existing_member:
            used = db.execute(
                "SELECT COUNT(DISTINCT openid) FROM memberships WHERE site_id=? AND auth_status<>'denied'", (site_id,)
            ).fetchone()[0]
            limit = max(1, int(site_row["max_openids"] or 1))
            if used >= limit:
                raise HTTPException(status_code=403, detail="该站点可达微信用户绑定上限（%d 人），请联系管理员调整" % limit)
        existing = db.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        if existing and (existing["openid"] != openid or existing["site_id"] != site_id):
            raise HTTPException(status_code=409, detail="device_id already bound")
    # Ask connector to install device public key (requires connector online)
    pair_id = secrets.token_hex(12)
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    pending_pair[pair_id] = fut
    try:
        await ws_send(site_id, {"type": "pair_device", "req_id": pair_id, "device_id": device_id, "pubkey": device_pubkey})
        ack = await asyncio.wait_for(fut, timeout=10.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="connector pair timeout")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="connector error")
    finally:
        pending_pair.pop(pair_id, None)
    if not ack.get("ok"):
        raise HTTPException(status_code=502, detail="connector rejected pairing")
    with _lock:
        db = _db()
        row = db.execute("SELECT * FROM memberships WHERE openid=? AND site_id=?", (openid, site_id)).fetchone()
        any_member = db.execute("SELECT 1 FROM memberships WHERE site_id=? LIMIT 1", (site_id,)).fetchone()
        if not row:
            db.execute(
                "INSERT INTO memberships(openid, site_id, role, created_at) VALUES(?,?,?,?)",
                (openid, site_id, "owner" if not any_member else "member", now),
            )
        if existing:
            db.execute("UPDATE devices SET pubkey=?, revoked=0 WHERE device_id=?", (device_pubkey, device_id))
        else:
            db.execute(
                "INSERT INTO devices(device_id, site_id, openid, pubkey, created_at, revoked) VALUES(?,?,?,?,?,0)",
                (device_id, site_id, openid, device_pubkey, now),
            )
        db.execute("UPDATE pair_tokens SET used=1 WHERE token_hash=?", (sha256_hex(token),))
        db.execute("UPDATE sites SET bind_code=? WHERE site_id=?", (confirm_code_of(token, site_id), site_id))
    site = db_row("SELECT * FROM sites WHERE site_id=?", (site_id,))
    return {
        "success": True,
        "data": {
            "site_id": site_id,
            "name": site["name"],
            "pubkey": site["pubkey"],
            "fingerprint": site["fingerprint"],
            "bind_code": site["bind_code"] if "bind_code" in site.keys() else "",
            "device_id": device_id,
        },
    }


def check_device(openid: str, site_id: str, device_id: str) -> None:
    member = db_row("SELECT 1 FROM memberships WHERE openid=? AND site_id=?", (openid, site_id))
    if not member:
        raise HTTPException(status_code=403, detail="not allowed")
    site_row = db_row("SELECT * FROM sites WHERE site_id=?", (site_id,))
    if not site_row or not wx_authorized(openid, site_row):
        raise HTTPException(status_code=403, detail="site or openid not authorized")
    dev = db_row(
        "SELECT 1 FROM devices WHERE device_id=? AND site_id=? AND openid=? AND revoked=0",
        (device_id, site_id, openid),
    )
    if not dev:
        raise HTTPException(status_code=403, detail="device not allowed")


@app.post("/api/relay/rpc/{site_id}")
async def relay_rpc(site_id: str, request: Request, authorization: Optional[str] = Header(None)):
    openid = get_openid(authorization)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    device_id = str(body.get("device_id") or "")
    box = str(body.get("box") or "")
    is_stream = bool(body.get("stream"))
    if not device_id or not box:
        raise HTTPException(status_code=400, detail="missing device_id or box")
    if len(box) > 4 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="payload too large")
    check_device(openid, site_id, device_id)
    if site_id not in sites_ws:
        raise HTTPException(status_code=503, detail="connector offline")

    rid = secrets.token_hex(12)
    if not is_stream:
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        pending_req[rid] = fut
        try:
            await ws_send(site_id, {"type": "http_req", "rid": rid, "device_id": device_id, "box": box})
            reply = await asyncio.wait_for(fut, timeout=REQ_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="relay timeout")
        finally:
            pending_req.pop(rid, None)
        if "error" in reply:
            raise HTTPException(status_code=502, detail=str(reply.get("error")))
        return {"success": True, "data": {"box": reply["box"]}}

    queue: asyncio.Queue = asyncio.Queue()
    stream_queues[rid] = queue
    try:
        await ws_send(site_id, {"type": "http_req", "rid": rid, "device_id": device_id, "box": box})
    except HTTPException:
        stream_queues.pop(rid, None)
        raise

    async def gen():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if item.get("type") == "res_start":
                    yield json.dumps({"box": item["box"]}, separators=(",", ":")) + "\n"
                elif item.get("type") == "res_chunk":
                    yield json.dumps({"box": item["box"]}, separators=(",", ":")) + "\n"
                elif item.get("type") == "res_end":
                    break
                elif item.get("type") == "res_error":
                    yield json.dumps({"error": item.get("message") or "connector error"}) + "\n"
                    break
        finally:
            stream_queues.pop(rid, None)
            try:
                await ws_send(site_id, {"type": "http_cancel", "rid": rid})
            except Exception:
                pass

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.websocket("/api/relay/connector/ws")
async def connector_ws(ws: WebSocket):
    await ws.accept()
    site_id = ""
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=10)
        hello = json.loads(raw)
        if hello.get("type") != "hello":
            await ws.close(code=4001)
            return
        site_id = str(hello.get("site_id") or "").strip()
        secret = str(hello.get("secret") or "").strip()
        name = str(hello.get("name") or "").strip()[:64]
        pubkey = str(hello.get("pubkey") or "").strip()
        plugin_id = str(hello.get("plugin_id") or "").strip()[:64]
        if plugin_id and not all(ch.isalnum() or ch == "_" for ch in plugin_id):
            plugin_id = ""
        if not site_id or not secret or len(site_id) > 64 or not pubkey:
            await ws.close(code=4002)
            return
        try:
            if len(base64.b64decode(pubkey)) != 32:
                await ws.close(code=4002)
                return
        except Exception:
            await ws.close(code=4002)
            return
        fp = fingerprint_of(pubkey)
        existing = db_row("SELECT * FROM sites WHERE site_id=?", (site_id,))
        if existing:
            if existing["secret_hash"] != sha256_hex(secret):
                await ws.close(code=4003)
                return
            final_name = name or str(existing["name"] or "")
            if final_name and db_row("SELECT site_id FROM sites WHERE lower(name)=lower(?) AND site_id<>?", (final_name, site_id)):
                await ws.close(code=4005)
                return
            update_plugin_id = plugin_id or str(existing["mp_plugin_id"] or "AgentTrustRelay")
            db_run(
                "UPDATE sites SET name=?, pubkey=?, fingerprint=?, last_seen=?, mp_plugin_id=? WHERE site_id=?",
                (final_name, pubkey, fp, time.time(), update_plugin_id, site_id),
            )
        else:
            if not name:
                await ws.close(code=4004)
                return
            if db_row("SELECT 1 FROM sites WHERE lower(name)=lower(?)", (name,)):
                await ws.close(code=4005)
                return
            default_auth = setting_get("new_site_auth", "pending") or "pending"
            if default_auth not in ("pending", "approved"):
                default_auth = "pending"
            db_run(
                "INSERT INTO sites(site_id, name, secret_hash, pubkey, fingerprint, created_at, last_seen, default_auth, max_openids, site_enabled, mp_plugin_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,1,?)",
                (site_id, name, sha256_hex(secret), pubkey, fp, time.time(), time.time(), default_auth, 1, plugin_id or "AgentTrustRelay"),
            )
        sites_ws[site_id] = ws
        sites_ws_lock.setdefault(site_id, asyncio.Lock())
        await ws.send_text(json.dumps({"type": "hello_ok", "site_id": site_id, "fingerprint": fp}))
        while True:
            text = await ws.receive_text()
            msg = json.loads(text)
            mtype = msg.get("type")
            rid = msg.get("rid") or msg.get("req_id")
            if mtype == "http_res":
                fut = pending_req.get(rid)
                if fut and not fut.done():
                    fut.set_result(msg)
            elif mtype == "res_error":
                fut = pending_req.get(rid)
                if fut and not fut.done():
                    fut.set_result({"error": msg.get("message") or "connector error"})
                q = stream_queues.get(rid)
                if q is not None:
                    await q.put(msg)
            elif mtype in ("res_start", "res_chunk", "res_end"):
                q = stream_queues.get(rid)
                if q is not None:
                    await q.put(msg)
            elif mtype == "pair_ack":
                fut = pending_pair.get(rid)
                if fut and not fut.done():
                    fut.set_result(msg)
            elif mtype == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if site_id and sites_ws.get(site_id) is ws:
            sites_ws.pop(site_id, None)
            # fail pending requests for this site? no site mapping kept; let timeouts handle
            try:
                db_run("UPDATE sites SET last_seen=? WHERE site_id=?", (time.time(), site_id))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Admin console (encrypted default config / site authorization / quotas)
# ---------------------------------------------------------------------------

ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Relay Gateway 管理</title>
<style>
body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#e6e8ee;margin:0;padding:14px}
h1{font-size:19px;margin:0 0 14px}h2{font-size:16px;margin:0 0 10px;color:#9ecbff}
.card{background:#171b22;border:1px solid #2a3140;border-radius:10px;padding:14px;margin:10px 0}
label{display:block;font-size:12px;color:#9aa4b2;margin:8px 0 3px}
input,select,button{font:inherit;color:#e6e8ee;background:#0f1319;border:1px solid #394354;border-radius:6px;padding:7px 8px;box-sizing:border-box;max-width:100%}
button{cursor:pointer;background:#2457a6;border-color:#2457a6}button.sec{background:#2b3444;border-color:#394354}
.row{display:flex;flex-wrap:wrap;gap:10px}.row>div{flex:1 1 190px}
.tblwrap{overflow-x:auto}table{width:100%;min-width:720px;border-collapse:collapse;font-size:12px}
th,td{border-bottom:1px solid #2a3140;padding:7px 5px;text-align:left;vertical-align:top}th{color:#9aa4b2;font-weight:normal;white-space:nowrap}
.muted{color:#8b95a5;font-size:12px}.pill{display:inline-block;padding:1px 7px;border-radius:99px;background:#2a3342;font-size:11px}
.toggle{cursor:pointer;user-select:none}.child td{background:#12161c}.child .site-cell{padding-left:18px;color:#8b95a5}
td input,td select{width:100%;font-size:12px;padding:5px}
#login{max-width:380px;margin:10vh auto}#app{display:none}
</style></head><body>
<div id="login" class="card"><h1>微信互联中转 · 网关管理</h1>
<label>账号</label><input id="lu" autocomplete="username" style="width:100%" placeholder="管理员账号">
<label>密码</label><input id="lp" type="password" autocomplete="current-password" style="width:100%" placeholder="密码">
<p class="muted" id="loginMsg"></p><button id="loginBtn" style="width:100%">登录</button></div>
<div id="app"><div style="display:flex;justify-content:space-between;align-items:center"><h1>微信互联中转 · 网关管理</h1><button class="sec" id="logout">退出</button></div>
<div class="card"><h2>默认小程序配置（仅显示已覆盖的值；留空使用默认）</h2>
<div class="row"><div><label>AppID</label><input id="s_appid" placeholder="可留空，填入覆盖当前"></div>
<div><label>AppSecret（留空不修改）</label><input id="s_secret" placeholder="已加密保存，留空不修改"></div>
<div><label>订阅模板 ID</label><input id="s_tpl" placeholder="可留空，填入覆盖当前"></div>
<div><label>Gateway 公开地址</label><input id="s_base" placeholder="可留空，填入覆盖当前"></div>
<div><label>新站点使用默认配置时</label><select id="s_new"><option value="pending">待授权</option><option value="approved">默认已授权</option></select></div></div>
<div style="margin-top:10px"><button id="saveSettings">保存配置</button> <span class="muted" id="setMsg"></span></div></div>

<div class="card"><h2>中心服务 Hub（多网关共享小程序时使用）</h2>
<div class="row"><div><label>启用 Hub 模式</label><select id="h_enabled"><option value="0">关闭（本地小程序配置）</option><option value="1">开启</option></select></div>
<div><label>Hub 地址</label><input id="h_url" placeholder="https://relay.example.com/hub"></div>
<div><label>Gateway ID</label><input id="h_gid" placeholder="在 Hub 管理页创建网关后获得"></div>
<div><label>Gateway Secret（留空不修改）</label><input id="h_secret" placeholder="已加密保存，留空不修改"></div>
</div>
<p class="muted">开启后登录和订阅消息经 Hub；AppSecret 只保存在 Hub，网关不再保存 openid。由环境变量配置时此卡片只读。</p>
<div style="margin-top:10px"><button id="saveHub">保存 Hub 配置</button> <span class="muted" id="hubMsg"></span></div></div>

<div class="card"><h2>管理员账号</h2>
<div class="row"><div><label>账号</label><input id="a_user"></div><div><label>当前密码</label><input id="a_cur" type="password" autocomplete="current-password"></div>
<div><label>新密码（留空不修改，至少 8 位）</label><input id="a_new" type="password" autocomplete="new-password"></div></div>
<div style="margin-top:10px"><button id="saveAccount">保存账号/密码</button> <span class="muted" id="accMsg"></span></div></div>

<div class="card"><h2>站点授权</h2><div class="tblwrap"><table id="siteTable"><thead><tr>
<th>站点名称</th><th>用户标识</th><th>可绑定数</th><th>授权状态</th><th>用户授权</th><th>保存</th></tr></thead><tbody></tbody></table></div>
<p class="muted">点击站点名称展开其他已绑定用户。第一个用户为站点管理员；后续用户为普通用户，只能设置用户授权，不能修改可绑定数。</p></div>

<div class="card"><h2>最近管理操作</h2><div id="audit" class="muted"></div></div></div>
<script>
let csrf='', configured=true, SITES=[], EXPANDED={};
async function api(path,opt){
 opt=opt||{}; const h=opt.headers||{}; h['Content-Type']='application/json'; if(opt.method&&opt.method!=='GET'&&csrf) h['X-CSRF-Token']=csrf;
 const r=await fetch(path,Object.assign({},opt,{headers:h,credentials:'same-origin'})); const j=await r.json().catch(()=>({}));
 if(!r.ok||j.success===false) throw new Error(j.detail||j.message||('HTTP '+r.status)); return j.data;
}
function esc(x){return String(x==null?'':x).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function val(id){return document.getElementById(id).value.trim();}
async function checkStatus(){try{const d=await api('/api/admin/status');configured=d.configured;}catch(e){configured=true;}
 document.getElementById('loginBtn').textContent=configured?'登录':'创建管理员账号';
 document.getElementById('loginMsg').textContent=configured?'':'首次使用：请设置管理员账号和密码（账号至少 3 位，密码至少 8 位）';}
document.getElementById('loginBtn').onclick=async()=>{try{const body={username:val('lu'),password:document.getElementById('lp').value};
 const d=await api(configured?'/api/admin/login':'/api/admin/setup',{method:'POST',body:JSON.stringify(body)});csrf=d.csrf;showApp();}catch(e){document.getElementById('loginMsg').textContent=e.message;}};
document.getElementById('lp').addEventListener('keydown',e=>{if(e.key==='Enter')document.getElementById('loginBtn').click();});
document.getElementById('logout').onclick=async()=>{try{await api('/api/admin/logout',{method:'POST'});}catch(e){}location.reload();};
function showApp(){document.getElementById('login').style.display='none';document.getElementById('app').style.display='block';load();}
async function boot(){try{const d=await api('/api/admin/me');csrf=d.csrf;showApp();}catch(e){await checkStatus();}}
async function load(){const d=await api('/api/admin/overview');SITES=d.sites||[];
 s_appid.value=(d.defaults&&d.defaults.appid)||'';s_secret.value='';s_tpl.value=(d.defaults&&d.defaults.template_id)||'';s_base.value=(d.defaults&&d.defaults.public_base_url)||'';s_new.value=(d.defaults&&d.defaults.new_site_auth)||'pending';
 document.getElementById('a_user').value=(d.admin&&d.admin.username)||'';
 const h=d.hub||{};document.getElementById('h_enabled').value=h.enabled?'1':'0';document.getElementById('h_url').value=h.url||'';document.getElementById('h_gid').value=h.gateway_id||'';document.getElementById('h_secret').value='';
 document.getElementById('h_secret').placeholder=h.secret_configured?'已加密保存，留空不修改':'未配置';
 for(const id of ['h_enabled','h_url','h_gid','h_secret','saveHub']){document.getElementById(id).disabled=!!h.env_locked;}
 document.getElementById('s_appid').placeholder=d.defaults.appid_overridden?'已覆盖，清空并保存恢复默认':'留空使用默认小程序配置';
 document.getElementById('s_secret').placeholder=d.defaults.secret_overridden?'已覆盖并加密保存，留空不修改':(d.defaults.secret_configured?'留空使用默认小程序密钥':'未配置，可填写 AppSecret');
 document.getElementById('s_tpl').placeholder=d.defaults.template_overridden?'已覆盖，清空并保存恢复默认':'留空使用默认小程序配置';
 document.getElementById('s_base').placeholder=d.defaults.public_base_url_overridden?'已覆盖，清空并保存恢复默认':'留空使用默认小程序配置';
 renderTable();renderAudit(d.audit||[]);}
document.getElementById('saveSettings').onclick=async()=>{try{const body={wx_appid:val('s_appid'),wx_appsecret:val('s_secret'),wx_template_id:val('s_tpl'),public_base_url:val('s_base'),new_site_auth:val('s_new')};await api('/api/admin/settings',{method:'PUT',body:JSON.stringify(body)});document.getElementById('setMsg').textContent='已保存';await load();}catch(e){document.getElementById('setMsg').textContent=e.message;}};
document.getElementById('saveHub').onclick=async()=>{try{const body={hub_enabled:val('h_enabled')==='1',hub_url:val('h_url'),hub_gateway_id:val('h_gid'),};const sec=val('h_secret');if(sec)body.hub_gateway_secret=sec;await api('/api/admin/hub',{method:'PUT',body:JSON.stringify(body)});document.getElementById('hubMsg').textContent='已保存';await load();}catch(e){document.getElementById('hubMsg').textContent=e.message;}};
document.getElementById('saveAccount').onclick=async()=>{try{const body={username:val('a_user'),current_password:document.getElementById('a_cur').value,new_password:document.getElementById('a_new').value};const d=await api('/api/admin/account',{method:'PUT',body:JSON.stringify(body)});alert(d.password_changed?'账号/密码已修改，请重新登录':'账号已修改，请重新登录');location.reload();}catch(e){document.getElementById('accMsg').textContent=e.message;}};
function renderTable(){const tb=document.querySelector('#siteTable tbody');tb.innerHTML='';
 for(const s of SITES){const ms=s.members||[];const first=ms.length?ms[0]:{openid:'',auth_status:'inherit'};const id='m_'+s.site_id;
  const tr=document.createElement('tr');
  const label=ms.length>1?`<span class="toggle" data-tg="${esc(s.site_id)}">${EXPANDED[s.site_id]?'▾':'▸'} ${esc(s.name)}</span>`:`${esc(s.name)}`;
  tr.innerHTML=`<td><div>${label}</div><div class="muted"><span class="pill">${s.online?'在线':'离线'}</span> ${esc(s.site_id)}</div></td>
  <td><div>${esc(first.openid||'未绑定')}</div><div class="muted">${first.openid?'站点管理员':''}</div></td>
  <td><input type="number" min="1" id="cnt_${id}" value="${s.max_openids}"></td>
  <td><select id="sa_${id}"><option value="pending">待授权</option><option value="approved">已授权</option><option value="denied">已禁止</option></select></td>
  <td>${first.openid?`<select id="ua_${id}"><option value="inherit">跟随站点</option><option value="approved">允许</option><option value="denied">禁止</option></select>`:'<span class="muted">—</span>'}</td>
  <td><button data-save="${esc(s.site_id)}">保存</button><div class="muted" id="msg_${id}"></div></td>`;
  tb.appendChild(tr);
  document.getElementById('sa_'+id).value=s.default_auth;
  if(first.openid) document.getElementById('ua_'+id).value=first.auth_status||'inherit';
  tr.querySelector('[data-tg]')&&(tr.querySelector('[data-tg]').onclick=()=>{EXPANDED[s.site_id]=!EXPANDED[s.site_id];renderTable();});
  tr.querySelector('[data-save]').onclick=async()=>{try{
   await api('/api/admin/sites/'+encodeURIComponent(s.site_id),{method:'PUT',body:JSON.stringify({default_auth:document.getElementById('sa_'+id).value,max_openids:parseInt(document.getElementById('cnt_'+id).value||'1',10)})});
   if(first.openid) await api('/api/admin/sites/'+encodeURIComponent(s.site_id)+'/members/'+encodeURIComponent(first.openid),{method:'PUT',body:JSON.stringify({auth_status:document.getElementById('ua_'+id).value})});
   document.getElementById('msg_'+id).textContent='已保存';await load();}catch(e){document.getElementById('msg_'+id).textContent=e.message;}};
  if(EXPANDED[s.site_id]&&ms.length>1){ms.slice(1).forEach((m,i)=>{const cid='c_'+s.site_id+'_'+i;const cr=document.createElement('tr');cr.className='child';
   cr.innerHTML=`<td class="site-cell">↳ 普通用户</td><td>${esc(m.openid)}</td><td><span class="muted">—（普通用户不可设置）</span></td><td><span class="muted">跟随站点</span></td>
   <td><select id="ua_${cid}"><option value="inherit">跟随站点</option><option value="approved">允许</option><option value="denied">禁止</option></select></td>
   <td><button data-csave="${cid}">保存</button><div class="muted" id="msg_${cid}"></div></td>`;
   tb.appendChild(cr);document.getElementById('ua_'+cid).value=m.auth_status||'inherit';
   cr.querySelector('[data-csave]').onclick=async()=>{try{await api('/api/admin/sites/'+encodeURIComponent(s.site_id)+'/members/'+encodeURIComponent(m.openid),{method:'PUT',body:JSON.stringify({auth_status:document.getElementById('ua_'+cid).value})});document.getElementById('msg_'+cid).textContent='已保存';await load();}catch(e){document.getElementById('msg_'+cid).textContent=e.message;}};
  });}
 }
}
function renderAudit(rows){document.getElementById('audit').innerHTML=rows.map(r=>`<div>${new Date(r.ts*1000).toLocaleString()} · ${esc(r.action)} · ${esc(r.detail)}</div>`).join('')||'暂无';}
boot();
</script></body></html>
"""


def _admin_credential_tag() -> str:
    return hashlib.sha256(str(setting_get("admin_password_hash", "")).encode("utf-8")).hexdigest()[:16]


def _admin_token_ok(raw: str) -> Optional[float]:
    if not raw or "." not in raw:
        return None
    exp_s, sig = raw.split(".", 1)
    try:
        exp = float(exp_s)
    except ValueError:
        return None
    if exp < time.time():
        return None
    want = hmac.new(_master_key(), f"admin:{int(exp)}:{_admin_credential_tag()}".encode(), hashlib.sha256).hexdigest()
    return exp if hmac.compare_digest(sig, want) else None


def _admin_cookie_ok(request: Request) -> Optional[float]:
    return _admin_token_ok(request.cookies.get("relay_admin", ""))


def _admin_request_exp(request: Request) -> Optional[float]:
    exp = _admin_cookie_ok(request)
    if exp is not None:
        return exp
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return _admin_token_ok(auth[7:].strip())
    return None


def _admin_require(request: Request, csrf: bool = False) -> float:
    exp = _admin_request_exp(request)
    if exp is None:
        raise HTTPException(status_code=401, detail="请先登录管理页")
    if csrf:
        want = _admin_csrf(exp)
        got = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(got, want):
            raise HTTPException(status_code=403, detail="CSRF token 无效")
    return exp


def _admin_csrf(exp: float) -> str:
    return hmac.new(_master_key(), f"csrf:{int(exp)}:{_admin_credential_tag()}".encode(), hashlib.sha256).hexdigest()


def _admin_cookie_value(exp: float) -> str:
    sig = hmac.new(_master_key(), f"admin:{int(exp)}:{_admin_credential_tag()}".encode(), hashlib.sha256).hexdigest()
    return f"{int(exp)}.{sig}"


def _admin_configured() -> bool:
    return bool(setting_get("admin_password_hash", ""))


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return HTMLResponse(ADMIN_HTML)


@app.get("/api/admin/status")
async def admin_status():
    return {"success": True, "data": {"configured": _admin_configured()}}


@app.post("/api/admin/setup")
async def admin_setup(request: Request, payload: Dict[str, Any]):
    if _admin_configured():
        raise HTTPException(status_code=409, detail="管理员账号已初始化")
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if len(username) < 3 or len(username) > 40:
        raise HTTPException(status_code=400, detail="账号长度需为 3-40 位")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="密码至少 8 位")
    setting_set("admin_username", username)
    setting_set("admin_password_hash", hash_password(password))
    exp = time.time() + 12 * 3600
    resp = JSONResponse({"success": True, "data": {"csrf": _admin_csrf(exp), "token": _admin_cookie_value(exp)}})
    resp.set_cookie("relay_admin", _admin_cookie_value(exp), max_age=12 * 3600, httponly=True, secure=ADMIN_COOKIE_SECURE, samesite="strict", path="/")
    audit("setup", "admin_created", {"username": username})
    return resp


def _client_ip(request: Request) -> str:
    """获取真实客户端 IP：优先 Nginx X-Real-IP，其次 XFF 最后一跳（防止客户端伪造首跳绕过锁定）。"""
    real = (request.headers.get("x-real-ip") or "").strip()
    if real:
        return real
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        ip = forwarded.split(",")[-1].strip()
        if ip:
            return ip
    return request.client.host if request.client else "?"


@app.post("/api/admin/login")
async def admin_login(request: Request, payload: Dict[str, Any]):
    if not _admin_configured():
        raise HTTPException(status_code=409, detail="管理员账号尚未初始化，请先创建")
    ip = _client_ip(request)
    now = time.time()
    cnt, until = _ADMIN_FAILS.get(ip, (0, 0.0))
    if cnt >= 5 and now < until:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")
    if cnt and until > 0 and now >= until:
        _ADMIN_FAILS.pop(ip, None)
        cnt = 0
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    ok_user = hmac.compare_digest(username, setting_get("admin_username", ADMIN_USERNAME))
    ok_pass = ok_user and verify_password(password, setting_get("admin_password_hash", ""))
    if not ok_pass:
        cnt += 1
        until = now + 600 if cnt >= 5 else 0.0
        _ADMIN_FAILS[ip] = (cnt, until)
        audit(ip, "admin_login_failed", {"username": username})
        raise HTTPException(status_code=401, detail="账号或密码错误")
    _ADMIN_FAILS.pop(ip, None)
    exp = time.time() + 12 * 3600
    resp = JSONResponse({"success": True, "data": {"csrf": _admin_csrf(exp), "token": _admin_cookie_value(exp)}})
    resp.set_cookie("relay_admin", _admin_cookie_value(exp), max_age=12 * 3600, httponly=True, secure=ADMIN_COOKIE_SECURE, samesite="strict", path="/")
    audit(ip, "admin_login_ok", {"username": username})
    return resp


@app.put("/api/admin/account")
async def admin_account_update(request: Request, payload: Dict[str, Any]):
    _admin_require(request, csrf=True)
    current = str(payload.get("current_password") or "")
    if not verify_password(current, setting_get("admin_password_hash", "")):
        raise HTTPException(status_code=401, detail="当前密码错误")
    new_username = str(payload.get("username", setting_get("admin_username", ADMIN_USERNAME)) or "").strip()
    if len(new_username) < 3 or len(new_username) > 40:
        raise HTTPException(status_code=400, detail="账号长度需为 3-40 位")
    new_password = str(payload.get("new_password") or "")
    if new_password and len(new_password) < 8:
        raise HTTPException(status_code=400, detail="新密码至少 8 位")
    setting_set("admin_username", new_username)
    if new_password:
        setting_set("admin_password_hash", hash_password(new_password))
    audit("admin", "update_admin_account", {"username": new_username, "password_changed": bool(new_password)})
    return {"success": True, "data": {"username": new_username, "password_changed": bool(new_password)}}


@app.post("/api/admin/logout")
async def admin_logout(request: Request):
    resp = JSONResponse({"success": True})
    resp.delete_cookie("relay_admin", path="/")
    return resp


@app.get("/api/admin/me")
async def admin_me(request: Request):
    exp = _admin_require(request)
    return {"success": True, "data": {"csrf": _admin_csrf(exp)}}


def _admin_overview() -> Dict[str, Any]:
    default = wx_default_config()
    sites = []
    for s in db_all("SELECT * FROM sites ORDER BY created_at ASC"):
        members = db_all("SELECT openid, role, auth_status FROM memberships WHERE site_id=? ORDER BY created_at ASC, rowid ASC", (s["site_id"],))
        sites.append({
            "site_id": s["site_id"], "name": s["name"], "online": s["site_id"] in sites_ws,
            "default_auth": s["default_auth"], "site_enabled": bool(int(s["site_enabled"] or 1)),
            "max_openids": int(s["max_openids"] or 1),
            "members": [
                {"openid": m["openid"], "role": "owner" if i == 0 else "member", "auth_status": m["auth_status"] or "inherit"}
                for i, m in enumerate(members)
            ],
        })
    audit_rows = db_all("SELECT ts, actor, action, detail FROM admin_audit ORDER BY id DESC LIMIT 50")
    appid_ov = setting_get("wx_appid_override", "")
    tpl_ov = setting_get("wx_template_id_override", "")
    base_ov = setting_get("public_base_url_override", "")
    return {
        "defaults": {
            "appid": appid_ov, "appid_overridden": bool(appid_ov),
            "secret_configured": bool(default["secret"]),
            "secret_overridden": bool(setting_get("wx_appsecret_override", "")),
            "template_id": tpl_ov, "template_overridden": bool(tpl_ov),
            "public_base_url": base_ov, "public_base_url_overridden": bool(base_ov),
            "new_site_auth": setting_get("new_site_auth", "pending"),
        },
        "admin": {"username": setting_get("admin_username", ADMIN_USERNAME)},
        "hub": {
            **hub_config(),
            "secret_configured": bool(hub_config().get("secret")),
            "secret": "",
            "env_locked": bool(HUB_ENABLED_ENV or HUB_URL_ENV or HUB_GATEWAY_ID_ENV or HUB_GATEWAY_SECRET_ENV),
        },
        "sites": sites,
        "audit": [{"ts": r["ts"], "actor": r["actor"], "action": r["action"], "detail": r["detail"]} for r in audit_rows],
    }


@app.get("/api/admin/overview")
async def admin_overview(request: Request):
    _admin_require(request)
    return {"success": True, "data": _admin_overview()}


@app.put("/api/admin/hub")
async def admin_hub_update(request: Request, payload: Dict[str, Any]):
    _admin_require(request, csrf=True)
    if HUB_ENABLED_ENV or HUB_URL_ENV or HUB_GATEWAY_ID_ENV or HUB_GATEWAY_SECRET_ENV:
        raise HTTPException(status_code=409, detail="当前由部署环境变量配置 Hub，请在插件配置中修改")
    if "hub_enabled" in payload:
        setting_set("hub_enabled", "1" if payload["hub_enabled"] else "0")
    if "hub_url" in payload:
        url = str(payload["hub_url"] or "").strip().rstrip("/")
        if url and not url.startswith("https://"):
            raise HTTPException(status_code=400, detail="Hub 地址必须为 https:// 地址")
        setting_set("hub_url", url)
    if "hub_gateway_id" in payload:
        setting_set("hub_gateway_id", str(payload["hub_gateway_id"] or "").strip())
    if "hub_gateway_secret" in payload:
        secret = str(payload["hub_gateway_secret"] or "").strip()
        if secret:
            setting_set("hub_gateway_secret_enc", enc_secret(secret), encrypted=True)
    audit("admin", "update_hub_settings", {k: ("***" if "secret" in k else payload[k]) for k in payload})
    cfg = hub_config()
    return {
        "success": True,
        "data": {
            **cfg,
            "secret": "",
            "secret_configured": bool(cfg.get("secret")),
            "env_locked": False,
        },
    }


@app.put("/api/admin/settings")
async def admin_settings(request: Request, payload: Dict[str, Any]):
    _admin_require(request, csrf=True)
    key_map = {
        "wx_appid": "wx_appid_override",
        "wx_template_id": "wx_template_id_override",
        "public_base_url": "public_base_url_override",
    }
    for key, ov_key in key_map.items():
        if key in payload:
            value = str(payload[key] or "").strip()
            if key == "public_base_url" and value and not value.startswith("https://"):
                raise HTTPException(status_code=400, detail="public_base_url 必须为 https:// 地址")
            if value:
                setting_set(ov_key, value)
            else:
                setting_del(ov_key)  # 清空即恢复部署者默认小程序配置
    if str(payload.get("wx_appsecret") or "").strip():
        setting_set("wx_appsecret_override", str(payload["wx_appsecret"]).strip(), encrypted=True)
    if "new_site_auth" in payload:
        v = str(payload["new_site_auth"] or "")
        if v not in ("pending", "approved"):
            raise HTTPException(status_code=400, detail="new_site_auth 无效")
        setting_set("new_site_auth", v)
    audit("admin", "update_default_settings", {k: ("***" if "secret" in k else payload[k]) for k in payload})
    return {"success": True, "data": _admin_overview()["defaults"]}


@app.put("/api/admin/sites/{site_id}")
async def admin_site_update(site_id: str, request: Request, payload: Dict[str, Any]):
    _admin_require(request, csrf=True)
    row = db_row("SELECT * FROM sites WHERE site_id=?", (site_id,))
    if not row:
        raise HTTPException(status_code=404, detail="站点不存在")
    default_auth = str(payload.get("default_auth", row["default_auth"]))
    if default_auth not in ("pending", "approved", "denied"):
        raise HTTPException(status_code=400, detail="default_auth 无效")
    site_enabled = 1 if payload.get("site_enabled", int(row["site_enabled"] or 1)) else 0
    try:
        max_openids = max(1, int(payload.get("max_openids", row["max_openids"] or 1)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="max_openids 无效")
    # 站点名称由插件上报写入数据库，管理页只读，不允许修改
    db_run(
        "UPDATE sites SET default_auth=?, site_enabled=?, max_openids=? WHERE site_id=?",
        (default_auth, site_enabled, max_openids, site_id),
    )
    audit("admin", "update_site", {"site_id": site_id, "default_auth": default_auth,
          "site_enabled": site_enabled, "max_openids": max_openids})
    return {"success": True, "data": _admin_overview()["sites"]}


@app.put("/api/admin/sites/{site_id}/members/{openid:path}")
async def admin_member_update(site_id: str, openid: str, request: Request, payload: Dict[str, Any]):
    _admin_require(request, csrf=True)
    status = str(payload.get("auth_status") or "inherit")
    if status not in ("inherit", "approved", "denied"):
        raise HTTPException(status_code=400, detail="auth_status 无效")
    row = db_row("SELECT wx_name FROM memberships WHERE site_id=? AND openid=?", (site_id, openid))
    if not row:
        raise HTTPException(status_code=404, detail="绑定关系不存在")
    wx_name = str(payload.get("wx_name", row["wx_name"] or "") or "").strip()[:64]
    db_run("UPDATE memberships SET auth_status=?, wx_name=? WHERE site_id=? AND openid=?", (status, wx_name, site_id, openid))
    audit("admin", "update_member_auth", {"site_id": site_id, "openid": openid, "auth_status": status, "wx_name": wx_name})
    return {"success": True, "data": {"site_id": site_id, "openid": openid, "auth_status": status, "wx_name": wx_name}}


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"success": False, "detail": exc.detail})
