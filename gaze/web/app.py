"""本地 Web 面板：设置配置、查看每日总结。

设计取舍
--------
* **只用标准库**（``http.server``），不引入 Flask/FastAPI。项目本来只需要
  httpx 一个依赖，加一个 Web 框架会让「装起来简单」这个优点消失。
* **只监听 127.0.0.1**。面板能读写 Cookie 与 API Key，绝不应暴露到局域网。
* **密钥不回显**：接口只返回「是否已配置 + 末 4 位」，提交时才写入。
* 数据全部来自本地 SQLite，不额外发请求；只有「抓取/生成」按钮才会联网。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import binascii
import hmac
import json
import os
import mimetypes
import signal
import socket
import socketserver
import stat
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import __version__
from ..config import Config, ConfigError, WebhookSettings, load_config
from ..digest.profile import (
    all_vocab,
    build_profile,
    previous_window,
    render_narrative,
    window_dates,
)
from .. import vocab as vocab_mod
from ..store import Store
from ..taxonomy import DEPTH_LABEL, DOMAIN_COLOR, DOMAIN_LABEL, FORMAT_LABEL, INTENT_LABEL
from .tomlwrite import dump_toml

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent.parent
GATEWAY_PREFIX = "/app/com-gaze"


def _header_values(headers: Any, name: str) -> list[str]:
    """Read repeated headers from either ``email.message.Message`` or a plain dict."""
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        return list(get_all(name) or [])
    raw = headers.get(name) if hasattr(headers, "get") else None
    if raw is None:
        return []
    return list(raw) if isinstance(raw, (list, tuple)) else [str(raw)]


def _gateway_access_status(headers: Any) -> tuple[int | None, str]:
    """Validate fnOS gateway identity headers.

    Only called for requests accepted on the Unix socket. A duplicate or
    non-numeric UID is rejected rather than trusted, so a local caller cannot
    smuggle a second identity header past a lenient upstream.
    """
    uids = _header_values(headers, "X-Trim-Userid")
    if len(uids) != 1 or not uids[0].isascii() or not uids[0].isdecimal():
        return 401, "请从 fnOS 应用入口登录后访问"
    roles = _header_values(headers, "X-Trim-Isadmin")
    if roles == ["true"]:
        return None, ""
    if roles != ["false"]:
        return 403, "飞牛账号身份无法确认"
    try:
        allowed = _config_path().with_name("gateway-users").read_text(encoding="utf-8").split()
    except (OSError, UnicodeError):
        allowed = []
    names = _header_values(headers, "X-Trim-Username")
    if len(names) == 1 and names[0] in allowed:
        return None, ""
    return 403, "此飞牛账号尚未获得观己访问权限"



def _config_path() -> Path:
    """配置文件位置：优先 GAZE_CONFIG_PATH（容器里挂目录更稳），否则用项目根。

    注意不要在模块加载时把路径定死——Docker 单文件挂载一旦出问题，
    改环境变量是唯一的补救手段。
    """
    env = os.environ.get("GAZE_CONFIG_PATH")
    if env:
        return Path(env).expanduser().resolve()
    return PROJECT_DIR / "config.toml"

_CONFIG_HEADER = """gaze 配置
由 Web 面板保存。此文件含敏感信息（Cookie / API Key），已在 .gitignore 中排除。
如需把密钥放到环境变量，删掉对应行并设置 BILI_SESSDATA / GAZE_LLM_API_KEY 即可。
"""


def _extract_models(payload: object) -> list[str]:
    """从 OpenAI 兼容的 /models 响应里取出模型 id 列表。"""
    raw = payload.get("data") if isinstance(payload, dict) else payload
    models: list[str] = []
    for item in raw or []:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("model")
            if mid:
                models.append(str(mid))
        elif isinstance(item, str):
            models.append(item)
    return sorted(set(models))


def _date_range(from_date: str, to_date: str, limit: int = 60) -> list[str]:
    """把区间展开成日期列表，采用**左闭右开**语义。

    2026-12-06 → 2026-12-07 表示「6 号 00:00 到 7 号 00:00」，即只有 6 号一天。
    起止同一天时按单日处理。
    """
    try:
        start = datetime.strptime(from_date, "%Y-%m-%d")
        end = datetime.strptime(to_date, "%Y-%m-%d")
    except ValueError:
        return []
    if end < start:
        start, end = end, start
    if end == start:
        return [start.strftime("%Y-%m-%d")]

    out: list[str] = []
    cursor = start
    while cursor < end and len(out) < limit:
        out.append(cursor.strftime("%Y-%m-%d"))
        cursor += timedelta(days=1)
    return out


_DATA_DIR_OVERRIDE: str | None = None
_BOUND_HOST: str = "127.0.0.1"
_BOUND_PORT: int = 8787
_RESTART_EVENT = threading.Event()
_SUPERVISED = False
# 统一网关（fnOS）模式：监听 Unix Socket，身份只信网关转发 Header
_GATEWAY_MODE = False


def request_restart(delay: float = 0.4) -> None:
    """稍等片刻再触发重启，给响应留出发送时间。"""
    def _fire():
        time.sleep(delay)
        _RESTART_EVENT.set()

    threading.Thread(target=_fire, daemon=True).start()


def _local_ipv4() -> list[str]:
    """列出本机非回环 IPv4，用于提示「局域网该用哪个地址访问」。"""
    import socket

    ips: set[str] = set()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ips.add(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    def usable(ip: str) -> bool:
        if ip.startswith("127.") or ip.startswith("169.254."):
            return False
        # 198.18.0.0/15 是基准测试保留段，常见于虚拟网卡，没有实际访问意义
        if ip.startswith("198.18.") or ip.startswith("198.19."):
            return False
        return True

    return sorted(ip for ip in ips if usable(ip))


def _load_cfg() -> Config:
    """统一配置入口：支持 --data-dir 覆盖（面板默认只读项目 config.toml）。

    CLI 传进来的 data_dir 必须在这里生效，否则 ``gaze --data-dir X serve``
    会静默忽略该参数，读到的仍是项目默认数据目录——排查起来很浪费时间。
    """
    overrides = None
    if _DATA_DIR_OVERRIDE:
        overrides = {"general": {"data_dir": _DATA_DIR_OVERRIDE}}
    path = _config_path()
    # 文件不存在或是目录时用内置默认值，不要把面板打死
    use = path if (path.exists() and path.is_file()) else None
    return load_config(use, overrides=overrides)


def _mask(value: str) -> dict[str, Any]:
    value = value or ""
    return {
        "configured": bool(value),
        "tail": value[-4:] if len(value) >= 8 else "",
        "length": len(value),
    }


def _env_overrides_metadata() -> list[dict[str, Any]]:
    """环境变量覆盖清单，供面板提示「该项由环境变量控制」。

    密钥类只报告「是否被覆盖」，元数据不返回变量值。
    """
    from ..config import _ENV_OVERRIDES

    secret_paths = {
        ("bilibili", "sessdata"),
        ("bilibili", "bili_jct"),
        ("bilibili", "buvid3"),
        ("llm", "api_key"),
        ("webhook", "secret"),
        ("webhook", "url"),
    }
    rows: list[dict[str, Any]] = []
    for env_name, path in _ENV_OVERRIDES.items():
        section, key = path[0], path[-1]
        rows.append({
            "env": env_name,
            "section": section,
            "key": key,
            "active": bool(os.environ.get(env_name)),
            "secret": (section, key) in secret_paths,
        })
    return rows


def _prepare_run_dates(body: dict[str, Any], cfg: Config) -> tuple[list[str], list[str], bool]:
    """校验单日或左闭右开区间，不修改任务状态。"""
    if any(k in body for k in ("from", "to")) and not (body.get("from") and body.get("to")):
        raise ValueError("请填写完整日期区间")
    if "date" in body and ("from" in body or "to" in body):
        raise ValueError("请选择单日或区间")
    for k in ("date", "from", "to"):
        if k in body:
            value = body[k]
            try:
                valid = isinstance(value, str) and datetime.fromisoformat(value).date().isoformat() == value
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("日期不合法，请使用 YYYY-MM-DD")
    single = body.get("date") or None
    from_date = body.get("from") or None
    to_date = body.get("to") or None

    try:
        tz = ZoneInfo(cfg.timezone)
    except Exception:
        tz = None
    today = (datetime.now(tz) if tz else datetime.now()).date()
    defaulted = not (from_date or single)
    if from_date:
        requested = _date_range(from_date, to_date)
    elif single:
        requested = [single]
    else:
        default = today if cfg.digest.window == "today" else today - timedelta(days=1)
        requested = [default.isoformat()]
    dates = [d for d in requested if d <= today.isoformat()]
    if not dates:
        raise ValueError("不能生成未来的日期（今天及以前才可选）")
    skipped = [d for d in requested if d > today.isoformat()]
    return dates, skipped, defaulted


def _same_webhook_destination(a: str, b: str) -> bool:
    """仅对飞书 token 补全；不同路径、参数或主机不共用密钥。"""
    from ..notify.feishu import normalize_url

    return bool(a and b) and normalize_url(a) == normalize_url(b)


def _submitted_credential(value: Any) -> str:
    text = str(value or "").strip()
    return "" if set(text) <= {"*", "•"} else text


def _resolve_webhook_test_secret(*, submitted: Any, test_url: str, saved: WebhookSettings) -> str:
    return _submitted_credential(submitted) or (
        saved.secret if _same_webhook_destination(test_url, saved.url) else ""
    )


def _pick_scan_credentials(*, requested_base: str, submitted_key: str,
                           saved_base: str, saved_key: str) -> tuple[str, str]:
    """为「扫描模型」挑选 Base URL 与 API Key。

    安全约束：Base URL 一旦变更，就不能把已保存（含环境变量）的 Key 发往新地址，
    必须由用户显式填写；否则返回空 Key，让上层提示补填。
    """
    saved_base = (saved_base or "").rstrip("/")
    requested_base = (requested_base or "").strip().rstrip("/")
    base = requested_base or saved_base
    if not base:
        raise ValueError("请先填写 Base URL")

    submitted_key = _submitted_credential(submitted_key)
    if submitted_key:
        key = submitted_key
    elif requested_base and requested_base != saved_base:
        key = ""
    else:
        key = saved_key or ""
    if not key:
        raise ValueError("请先填写 API Key（或先在设置里保存）")
    return base, key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止跟随重定向：避免 Authorization 头被 30x 转发到其它主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


PBKDF2_ROUNDS = 200_000
PUBLIC_ASSET_CACHE_SEC = 86400       # 界面样式/脚本/品牌图：一天，靠 ETag 校验更新
MAX_JSON_BYTES = 1024 * 1024          # 未鉴权请求体上限，防内存打满
CLIENT_TIMEOUT_SEC = 30              # 慢连接不能无限占着线程
LOGIN_WINDOW_SEC = 60
LOGIN_MAX_FAILURES = 5
PBKDF2_SEMAPHORE = threading.BoundedSemaphore(2)
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


class PayloadTooLarge(Exception):
    """请求体超过 MAX_JSON_BYTES，映射为 413。"""


def _login_blocked(key: str) -> int:
    """滑动窗口限流：窗口内失败次数过多返回需要等待的秒数，0 表示放行。"""
    now = time.monotonic()
    with _LOGIN_LOCK:
        hits = [stamp for stamp in _LOGIN_FAILURES.get(key, []) if now - stamp < LOGIN_WINDOW_SEC]
        _LOGIN_FAILURES[key] = hits
    if len(hits) < LOGIN_MAX_FAILURES:
        return 0
    return max(1, int(LOGIN_WINDOW_SEC - (now - hits[0])))


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    with _LOGIN_LOCK:
        hits = [stamp for stamp in _LOGIN_FAILURES.get(key, []) if now - stamp < LOGIN_WINDOW_SEC]
        hits.append(now)
        _LOGIN_FAILURES[key] = hits[-LOGIN_MAX_FAILURES * 2:]


def _clear_login_failures(key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(key, None)


THUMB_HOST_SUFFIXES = (".hdslb.com", ".bilibili.com", ".bilivideo.com", ".biliimg.com")
THUMB_MAX_BYTES = 6 * 1024 * 1024


def _thumb_url_allowed(url: str) -> bool:
    """只代理 B 站自己的图片域名，避免变成任意 URL 代理。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if parts.port not in (None, 80, 443):
        return False
    return any(host == s.lstrip(".") or host.endswith(s) for s in THUMB_HOST_SUFFIXES)


def _thumb_cache_path(cache_dir: Path, url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
    return cache_dir / "covers" / f"thumb-{digest}.img"


def _thumb_target_safe(url: str) -> bool:
    """解析后的主机必须仍是 B 站图床，且不能落在内网/回环/元数据地址。"""
    if not _thumb_url_allowed(url):
        return False
    import ipaddress
    import socket

    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _fetch_thumb(url: str) -> bytes | None:
    """同步拉取封面；失败返回 None（前端会退回占位）。

    只允许 B 站图床，且禁止跟随 30x 跳转——否则一个被劫持的图床域名就能把
    请求引到内网或云元数据地址上。
    """
    if not _thumb_target_safe(url):
        return None
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; gaze/1.0)",
        "Referer": "https://www.bilibili.com/",
        "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
    })
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=12) as resp:
            if resp.status != 200 or not _thumb_target_safe(resp.geturl()):
                return None
            data = resp.read(THUMB_MAX_BYTES + 1)
    except Exception:
        return None
    if not data or len(data) > THUMB_MAX_BYTES:
        return None
    return data


def _panel_token() -> str:
    """环境变量里的明文口令（Docker / 脚本场景优先）。"""
    return os.getenv("GAZE_PANEL_TOKEN", "").strip()


def _web_auth_settings() -> dict[str, Any]:
    """读取 config.toml 里的 [web] 安全设置。"""
    try:
        raw = _read_raw_config()
    except ConfigError:
        return {}
    web = raw.get("web") or {}
    return web if isinstance(web, dict) else {}


def _hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return salt.hex(), digest.hex()


def _password_matches(password: str, salt_hex: str, expected_hex: str) -> bool:
    if not (password and salt_hex and expected_hex):
        return False
    try:
        _, digest = _hash_password(password, salt_hex)
    except ValueError:
        return False
    return hmac.compare_digest(digest, expected_hex)


def _config_password_enabled() -> bool:
    auth = _web_auth_settings()
    return bool(auth.get("auth_enabled") and auth.get("auth_hash") and auth.get("auth_salt"))


def _panel_auth_required() -> bool:
    """需要口令：环境变量给了口令，或在设置里开启了口令，或强制要求。"""
    if _panel_token() or _config_password_enabled():
        return True
    publish_host = os.environ.get("GAZE_PUBLISH_HOST", "127.0.0.1").strip()
    return (publish_host not in {"127.0.0.1", "::1", "[::1]"}
            or os.environ.get("GAZE_REQUIRE_PANEL_AUTH", "").strip().lower() in {"1", "true", "yes", "on"})


SESSION_COOKIE = "gaze_session"
SESSION_DAYS = 30


def _session_secret() -> str:
    """会话签名密钥：优先环境变量，否则用配置文件里的哈希派生（重启后仍有效）。"""
    env = os.getenv("{{PASSWORD_bkvs3s4c}}", "").strip()
    if env:
        return env
    token = _panel_token()
    if token:
        return hmac.new(token.encode("utf-8"), b"gaze-session", hashlib.sha256).hexdigest()
    auth = _web_auth_settings()
    material = f"{auth.get('auth_salt', '')}:{auth.get('auth_hash', '')}"
    return hmac.new(b"gaze-session", material.encode("utf-8"), hashlib.sha256).hexdigest()


def _session_value() -> str:
    """当前应下发的 cookie 值。

    与口令哈希、登出纪元一起派生：改口令或点「退出登录」都会让旧 cookie 失效。
    """
    auth = _web_auth_settings()
    material = f"{auth.get('auth_salt', '')}:{auth.get('auth_hash', '')}:{auth.get('auth_epoch', 0)}"
    expires = int(time.time()) + SESSION_DAYS * 86400
    mac = hmac.new(_session_secret().encode("utf-8"),
                   f"{material}|{expires}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{expires}.{mac}"


def _session_cookie_header(value: str) -> str:
    """会话 Cookie；局域网面板常是明文 http，故不加 Secure，但必须 HttpOnly + SameSite。"""
    base = f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax"
    return f"{base}; Max-Age=0" if not value else f"{base}; Max-Age={SESSION_DAYS * 86400}"


def _session_valid(headers: Any) -> bool:
    if not _panel_auth_required():
        return True
    raw = headers.get("Cookie") or ""
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name != SESSION_COOKIE or not value:
            continue
        candidate = value.strip('"')
        expires_text, _, mac = candidate.partition(".")
        try:
            expires = int(expires_text)
        except ValueError:
            return False
        # 服务端也要判断过期，不能只依赖浏览器丢弃 cookie
        if expires <= int(time.time()) or not mac:
            return False
        expected = _session_value()
        return hmac.compare_digest(f"{expires}.{mac}", expected)
    return False


def _bump_auth_epoch() -> None:
    """让所有已下发的 cookie 立即失效（退出登录 / 改口令时用）。"""
    try:
        raw = _read_raw_config()
    except ConfigError:
        return
    web = raw.setdefault("web", {})
    try:
        epoch = int(web.get("auth_epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    web["auth_epoch"] = epoch + 1
    try:
        _write_config(raw)
    except (ConfigError, OSError):
        pass


def _check_password(password: str) -> bool:
    token = _panel_token()
    if token:
        return hmac.compare_digest(password.encode("utf-8"), token.encode("utf-8"))
    auth = _web_auth_settings()
    return _password_matches(password, str(auth.get("auth_salt") or ""),
                             str(auth.get("auth_hash") or ""))


def _panel_authorized(headers: Any) -> bool:
    """已登录判定：会话 cookie 优先，同时兼容 Basic（CLI / curl）。"""
    if not _panel_auth_required():
        return True
    if _session_valid(headers):
        return True
    scheme, _, value = headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "basic" or not value:
        return False
    try:
        username, sep, password = base64.b64decode(value, validate=True).partition(b":")
    except (binascii.Error, ValueError):
        return False
    if not sep or not hmac.compare_digest(username, b"gaze"):
        return False
    try:
        return _check_password(password.decode("utf-8"))
    except UnicodeDecodeError:
        return False


class AppState:
    """进程内状态：任务进度与日志。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.progress = {"total": 0, "completed": 0, "current_date": None}
        self.logs: list[str] = []
        self.last_result: dict[str, Any] | None = None

    def log(self, message: str) -> None:
        with self.lock:
            stamp = datetime.now().strftime("%H:%M:%S")
            self.logs.append(f"[{stamp}] {message}")
            if len(self.logs) > 400:
                del self.logs[:-400]

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "logs": list(self.logs[-120:]),
                "progress": dict(self.progress),
                "last_result": self.last_result,
            }


STATE = AppState()


# --------------------------------------------------------------------- 配置
def _config_payload(cfg: Config) -> dict[str, Any]:
    return {
        "general": {"timezone": cfg.timezone, "data_dir": str(cfg.data_dir)},
        "bilibili": {
            "sessdata": _mask(cfg.bilibili.sessdata),
            "bili_jct": _mask(cfg.bilibili.bili_jct),
            "request_interval": cfg.bilibili.request_interval,
            "risk_policy": cfg.bilibili.risk_policy,
        },
        "llm": {
            "base_url": cfg.llm.base_url,
            "base_url_configured": bool(cfg.llm.base_url),
            "api_key": _mask(cfg.llm.api_key),
            "item_model": cfg.llm.item_model,
            "digest_model": cfg.llm.digest_model,
            "vision_model": cfg.llm.vision_model,
            "temperature": cfg.llm.temperature,
        },
        "vision": {
            "enabled": cfg.vision.enabled,
            "max_frames": cfg.vision.max_frames,
            "min_interval_sec": cfg.vision.min_interval_sec,
            "scene_detect": cfg.vision.scene_detect,
            "frame_long_edge": cfg.vision.frame_long_edge,
        },
        "digest": {
            "window": cfg.digest.window,
            "max_videos_per_day": cfg.digest.max_videos_per_day,
            "include_trend": cfg.digest.include_trend,
            "trend_days": cfg.digest.trend_days,
            "merge_repeats": cfg.digest.merge_repeats,
        },
        "render": {"formats": cfg.render.formats, "filename": cfg.render.filename},
        "web": {
            "allow_lan": cfg.allow_lan,
            "port": cfg.web_port,
            # 当前进程实际监听的地址；与 allow_lan 不一致说明「改了还没重启」
            "listening_lan": (not _GATEWAY_MODE) and _BOUND_HOST not in ("127.0.0.1", "localhost"),
            "bound_host": None if _GATEWAY_MODE else _BOUND_HOST,
            "bound_port": None if _GATEWAY_MODE else _BOUND_PORT,
            "urls": ([] if _GATEWAY_MODE
                     else [f"http://{ip}:{cfg.web_port}" for ip in _local_ipv4()]),
            # 统一网关模式：由 fnOS 转发到 Unix Socket，不再有独立端口/口令
            "gateway_managed": _GATEWAY_MODE,
            "gateway_url": (GATEWAY_PREFIX + "/") if _GATEWAY_MODE else "",
            # 哪些配置项正被环境变量覆盖（前端据此提示「该项由环境变量控制」）
            "env_overrides": _env_overrides_metadata(),
            "docker_managed": "GAZE_PUBLISH_HOST" in os.environ,
            # 面板口令：开启状态 + 是否由环境变量接管（环境变量优先，界面不可改）
            # 网关模式下鉴权由 fnOS 负责，本面板不再有口令。
            "auth_enabled": _GATEWAY_MODE or _panel_auth_required(),
            "auth_from_env": (not _GATEWAY_MODE) and bool(_panel_token()),
            "auth_by_config": (not _GATEWAY_MODE) and _config_password_enabled(),
            "auth_mode": "gateway" if _GATEWAY_MODE else "password",
        },
        "webhook": {
            "enabled": cfg.webhook.enabled,
            # URL 本身即凭据（含 token / access_token），不回显；只告知是否已配置。
            # 前端提交空 URL 表示「保持不变」。
            "url_configured": bool(cfg.webhook.url),
            "format": cfg.webhook.format,
            "mode": cfg.webhook.mode,
            "secret": _mask(cfg.webhook.secret),
            "report_url": cfg.webhook.report_url,
        },
    }


def _read_raw_config() -> dict[str, Any]:
    """读回已有 config.toml 的原始结构，保存时只覆盖用户改动的字段。"""
    path = _config_path()
    if not path.exists():
        # 首次：以完整默认值为底，这样第一次保存就得到一份齐全、可读的配置
        import copy

        from ..config import DEFAULT_CONFIG

        return copy.deepcopy(DEFAULT_CONFIG)
    if path.is_dir():
        # docker 单文件挂载时宿主机文件不存在 → docker 会建成同名目录
        raise ConfigError(
            f"{path} 是个目录而不是文件：多半是 docker 挂载时宿主机没有 config.toml。"
            "请先创建该文件，或改用 GAZE_CONFIG_PATH 挂载一个目录。"
        )
    try:
        import tomllib

        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError("无法读取现有配置，未覆盖原文件。请检查 TOML 格式与文件权限。") from exc


def _write_config(raw: dict[str, Any]) -> None:
    """写配置：先写临时文件再替换；挂载文件不支持 rename 时退回就地写。"""
    path = _config_path()
    if path.is_dir():
        raise ConfigError(
            f"{path} 是个目录而不是文件：docker 单文件挂载前请先在宿主机创建 config.toml。"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    text = dump_toml(raw, header=_CONFIG_HEADER)

    temp = path.with_name(path.name + ".tmp")
    try:
        # 配置里有 Cookie 与 API Key，别让同机其他用户读到
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(temp, path)
        if path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return
    except OSError:
        # bind mount 的文件不能被 rename 覆盖（EBUSY），退回就地写
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    with path.open("w", encoding="utf-8") as fh:
        fh.write(text)


def _apply_auth(web: dict[str, Any], raw: dict[str, Any]) -> None:
    """开启/关闭面板口令。开启时必须给新口令，避免写出一个永远登不进去的配置。"""
    if _panel_token():
        raise ConfigError("面板口令由环境变量 GAZE_PANEL_TOKEN 控制，请在部署环境中修改")
    enabled = bool(web.get("auth_enabled"))
    password = str(web.get("auth_password") or "")
    section = raw.setdefault("web", {})
    if not enabled:
        section["auth_enabled"] = False
        section.pop("auth_hash", None)
        section.pop("auth_salt", None)
        return
    if len(password) < 10:
        if not (section.get("auth_enabled") and section.get("auth_hash")):
            raise ConfigError("启用口令时，请设置至少 10 位的新口令")
        section["auth_enabled"] = True
        return
    salt, digest = _hash_password(password)
    try:
        epoch = int(section.get("auth_epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    section.update({"auth_enabled": True, "auth_salt": salt, "auth_hash": digest,
                    "auth_epoch": epoch + 1})


def _apply_settings(body: dict[str, Any], current: Config) -> dict[str, Any]:
    raw = _read_raw_config()

    def put(section: str, key: str, value: Any, *, secret: bool = False) -> None:
        # 密钥字段：空字符串表示“保持不变”，避免前端用星号回传把密钥洗掉
        if secret and (value is None or value == "" or set(str(value)) <= {"*", "•"}):
            return
        raw.setdefault(section, {})[key] = value

    bili = body.get("bilibili") or {}
    put("bilibili", "sessdata", bili.get("sessdata"), secret=True)
    put("bilibili", "bili_jct", bili.get("bili_jct"), secret=True)
    if "risk_policy" in bili:
        put("bilibili", "risk_policy", str(bili["risk_policy"]))
    if "request_interval" in bili:
        put("bilibili", "request_interval", float(bili["request_interval"]))

    llm = body.get("llm") or {}
    new_base = str(llm.get("base_url") or "").strip().rstrip("/")
    submitted_key = _submitted_credential(llm.get("api_key"))
    cur_base = (current.llm.base_url or "").rstrip("/")
    # Base URL 变了：不能把已保存 / 环境变量里的 Key 绑到新地址上。
    if new_base and new_base != cur_base and os.environ.get("GAZE_LLM_API_KEY"):
        raise ConfigError("更换 Base URL 前，请先更改环境变量中的 API Key")
    if new_base and new_base != cur_base and not submitted_key and current.llm.has_key:
        raise ConfigError(
            "修改 Base URL 时必须同时填写 API Key："
            "为避免把已保存（或环境变量）的密钥发往新地址，不会自动复用。"
        )
    put("llm", "api_key", submitted_key, secret=True)
    if new_base:
        put("llm", "base_url", new_base)
    for key in ("item_model", "digest_model", "vision_model"):
        if llm.get(key):
            put("llm", key, str(llm[key]))
    if llm.get("temperature") is not None:
        put("llm", "temperature", float(llm["temperature"]))

    vision = body.get("vision") or {}
    if "enabled" in vision:
        put("vision", "enabled", bool(vision["enabled"]))
    if vision.get("max_frames") is not None:
        put("vision", "max_frames", max(1, min(2000, int(vision["max_frames"]))))
    if vision.get("min_interval_sec") is not None:
        put("vision", "min_interval_sec", max(1, int(vision["min_interval_sec"])))
    if "scene_detect" in vision:
        put("vision", "scene_detect", bool(vision["scene_detect"]))
    if vision.get("frame_long_edge") is not None:
        put("vision", "frame_long_edge", max(256, int(vision["frame_long_edge"])))

    digest = body.get("digest") or {}
    for key in ("window", "filename"):
        if digest.get(key):
            put("digest", key, str(digest[key]))
    if digest.get("max_videos_per_day") is not None:
        put("digest", "max_videos_per_day", int(digest["max_videos_per_day"]))
    if digest.get("include_trend") is not None:
        put("digest", "include_trend", bool(digest["include_trend"]))

    web = body.get("web") or {}
    if _GATEWAY_MODE:
        # 网关模式下没有独立端口，也没有面板口令；这些控件不应被写回配置。
        if "auth_enabled" in web and bool(web.get("auth_enabled")):
            raise ConfigError("统一网关模式不支持面板口令，登录由 fnOS 负责")
    else:
        if "allow_lan" in web:
            put("web", "allow_lan", bool(web["allow_lan"]))
        if web.get("port"):
            put("web", "port", int(web["port"]))
        if "auth_enabled" in web:
            _apply_auth(web, raw)

    hook = body.get("webhook") or {}
    if hook:
        # 按 URL 校正格式：飞书地址配成「自定义/企业微信」会 200 但报 19002，
        # 看起来成功其实发不出去，这里直接按域名纠正。
        from ..notify.webhook import detect_format

        detected = detect_format(str(hook.get("url") or current.webhook.url))
        if detected:
            hook = {**hook, "format": detected}
        if "enabled" in hook:
            put("webhook", "enabled", bool(hook["enabled"]))
        if _submitted_credential(hook.get("url")):
            from ..notify import feishu as _fs

            raw_url = str(hook.get("url") or "").strip()
            # 只填 token 时自动拼成完整地址
            if raw_url and not raw_url.lower().startswith("http"):
                raw_url = _fs.normalize_url(raw_url)
            if not _same_webhook_destination(raw_url, current.webhook.url) and current.webhook.secret:
                if os.environ.get("GAZE_WEBHOOK_SECRET"):
                    raise ConfigError("更换 Webhook 地址前，请先更改环境变量中的加签密钥")
                # 换了地址就不能沿用旧地址的加签密钥
                put("webhook", "secret", "")
            put("webhook", "url", raw_url)
        for key in ("format", "mode"):
            if hook.get(key):
                put("webhook", key, str(hook[key]).lower())
        # secret 与其它密钥一致：留空表示不修改
        put("webhook", "secret", _submitted_credential(hook.get("secret")), secret=True)
        if hook.get("report_url") is not None:
            put("webhook", "report_url", str(hook.get("report_url") or ""))

    GENERAL_KEYS = ("general", "transcript", "privacy", "web", "webhook")
    if "general" in raw and "data_dir" in raw.get("general", {}):
        pass  # 数据目录不从 Web 改，避免中途迁移
    for section in GENERAL_KEYS:
        raw.setdefault(section, {})

    _write_config(raw)
    return raw


# --------------------------------------------------------------------- 数据
def _store_and_config() -> tuple[Config, Store]:
    cfg = _load_cfg()
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    # 词表是 AI 逐步长出来的：每次进来都从库同步一次，保证渲染用的是最新标签
    vocab_mod.ensure_seeds(store)
    vocab_mod.sync_labels(store)
    return cfg, store


_BACKUP_TICKETS: dict[str, dict[str, Any]] = {}
_BACKUP_LOCK = threading.Lock()
_BACKUP_TICKET_TTL = 600.0
_BACKUP_MAX_TICKETS = 1
_RESTORE_LOCK = threading.Lock()
_PANEL_ACTIVITY_LOCK = threading.Lock()
_PANEL_ACTIVE = 0
_PREVIEW_LOCK = threading.Lock()


def _guard_panel_storage(method):
    """Exclude in-flight reads, settings writes and new jobs during a snapshot or restore."""
    from functools import wraps

    @wraps(method)
    def guarded(self):
        global _PANEL_ACTIVE
        route = self._route_path()
        if route == "/healthz":
            return method(self)
        exclusive = method.__name__ == "do_POST" and route in (
            "/api/backup/create", "/api/backup/restore",
        )
        with _PANEL_ACTIVITY_LOCK:
            busy = _RESTORE_LOCK.locked() or (exclusive and _PANEL_ACTIVE > 0)
            if not busy:
                if exclusive:
                    _RESTORE_LOCK.acquire()
                else:
                    _PANEL_ACTIVE += 1
        if busy:
            self._error("面板正忙，请稍后重试备份或恢复", 409)
            return
        try:
            return method(self)
        finally:
            with _PANEL_ACTIVITY_LOCK:
                if exclusive:
                    _RESTORE_LOCK.release()
                else:
                    _PANEL_ACTIVE -= 1

    return guarded


def _backup_module():
    """惰性导入，避免未装 cryptography 时影响其它功能。"""
    from .. import backup

    return backup


def _gateway_is_admin(headers: Any) -> bool:
    return _header_values(headers, "X-Trim-Isadmin") == ["true"]





def _issue_backup_ticket(checked: Any, actor: str) -> str:
    import secrets

    token = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _BACKUP_LOCK:
        expired = [k for k, v in _BACKUP_TICKETS.items() if now - v["created"] > _BACKUP_TICKET_TTL]
        for key in expired:
            _BACKUP_TICKETS.pop(key, None)
        while len(_BACKUP_TICKETS) >= _BACKUP_MAX_TICKETS:
            _BACKUP_TICKETS.pop(next(iter(_BACKUP_TICKETS)))
        _BACKUP_TICKETS[token] = {"checked": checked, "actor": actor, "created": now}
    expiry = threading.Timer(_BACKUP_TICKET_TTL, _expire_backup_ticket, args=(token,))
    expiry.daemon = True
    expiry.start()
    return token


def _expire_backup_ticket(token: str) -> None:
    with _BACKUP_LOCK:
        _BACKUP_TICKETS.pop(token, None)


def _take_backup_ticket(token: str, actor: str) -> Any:
    now = time.monotonic()
    with _BACKUP_LOCK:
        entry = _BACKUP_TICKETS.get(token)
        if entry is None or entry["actor"] != actor or now - entry["created"] > _BACKUP_TICKET_TTL:
            return None
        del _BACKUP_TICKETS[token]
        return entry["checked"]


def _dates_payload(cfg: Config, store: Store) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for date in store.dates_with_events(60):
        events = store.events_for_date(date)
        daily = store.get_daily_digest(date)
        bvids = [e.bvid for e in events]
        digests = store.digests_for_bvids(bvids)
        done = sum(1 for d in digests.values() if d.get("status") == "done")
        out.append({
            "date": date,
            "videos": len(events),
            "summarized": done,
            "minutes": round(sum(e.watched_seconds for e in events) / 60, 1),
            "has_digest": bool(daily and daily.get("overview_md")),
        })
    return out


def _dedupe_tags(tags: list[Any], topics: list[Any]) -> list[str]:
    """细分主题已覆盖的词，不再在「标签」里重复展示。"""
    topic_set = {str(t).strip().lower() for t in topics if str(t).strip()}
    out: list[str] = []
    for tag in tags:
        text = str(tag).strip()
        if text and text.lower() not in topic_set:
            out.append(text)
    return out


def _digest_payload(cfg: Config, store: Store, date: str) -> dict[str, Any]:
    events = store.events_for_date(date)
    bvids = [e.bvid for e in events]
    digests = store.digests_for_bvids(bvids)
    metas = {b: (store.get_video_meta(b) or {}) for b in bvids}
    tag_map = store.tags_for_bvids(bvids)
    daily = store.get_daily_digest(date) or {}

    for ev in events:
        if not ev.duration:
            d = int(metas.get(ev.bvid, {}).get("duration") or 0)
            if d:
                ev.duration = d

    from ..digest.analyzer import compute_stats

    stats = compute_stats(events, digests, ZoneInfo(cfg.timezone), date).as_dict()

    items = []
    for ev in events:
        digest = digests.get(ev.bvid) or {}
        tr = store.get_transcript(ev.bvid) or {}
        meta = metas.get(ev.bvid) or {}
        tagrow = tag_map.get(ev.bvid) or {}
        items.append({
            "bvid": ev.bvid,
            "title": ev.title or meta.get("title") or ev.bvid,
            "up": ev.up_name or meta.get("up_name") or "",
            "url": ev.url,
            "cover": ev.cover_url or meta.get("cover_url") or "",
            "watched_at": datetime.fromtimestamp(ev.view_at, ZoneInfo(cfg.timezone)).strftime("%H:%M"),
            "watch_minutes": round(ev.watched_seconds / 60, 1),
            "duration_minutes": round((ev.duration or 0) / 60, 1),
            "completion": round(ev.watched_seconds / ev.duration, 2) if ev.duration and ev.watched_seconds else 0.0,
            "one_liner": digest.get("one_liner") or "",
            "summary": digest.get("summary") or "",
            "key_points": digest.get("key_points") or [],
            "chapters": digest.get("chapters") or [],
            "tags": _dedupe_tags(digest.get("tags") or [], tagrow.get("topics") or []),
            "category": digest.get("category") or "",
            "quality_score": digest.get("quality_score"),
            "action_items": digest.get("action_items") or [],
            "ads": digest.get("ads") or [],
            "evidence": (digest.get("visual") or {}).get("evidence_quality") or "unknown",
            "status": digest.get("status") or "pending",
            "error": digest.get("error") or "",
            "transcript_source": tr.get("source") or "",
            "transcript_chars": tr.get("chars") or 0,
            "transcript_notes": tr.get("notes") or "",
            "domain": tagrow.get("domain") or "",
            "domain_label": DOMAIN_LABEL.get(tagrow.get("domain") or "", ""),
            "domain_color": DOMAIN_COLOR.get(tagrow.get("domain") or "", ""),
            "format": tagrow.get("format") or "",
            "format_label": FORMAT_LABEL.get(tagrow.get("format") or "", ""),
            "intent": tagrow.get("intent") or "",
            "intent_label": INTENT_LABEL.get(tagrow.get("intent") or "", ""),
            "depth": tagrow.get("depth") or "",
            "depth_label": DEPTH_LABEL.get(tagrow.get("depth") or "", ""),
            "topics": tagrow.get("topics") or [],
            "tag_source": tagrow.get("source") or "",
        })

    return {
        "date": date,
        "stats": stats,
        "analysis": {
            "overview_md": daily.get("overview_md") or "",
            "themes": daily.get("themes") or [],
            "insights": daily.get("insights") or [],
            "trends": daily.get("trends") or {},
        },
        "items": items,
    }


def _profile_payload(cfg: Config, store: Store, *, days: int = 30,
                     date_to: str | None = None) -> dict[str, Any]:
    """个人画像：把逐条主题标签聚合成长期兴趣结构。"""
    tz = ZoneInfo(cfg.timezone)
    days = max(1, min(365, int(days)))
    if not date_to:
        known = store.dates_with_events(1)
        date_to = known[0] if known else datetime.now(tz).strftime("%Y-%m-%d")

    dates = window_dates(date_to, days)
    rows = store.tag_rows_for_dates(dates)
    prev_from, prev_to = previous_window(dates[0], days, tz)
    prev_rows = store.tag_rows_for_dates(window_dates(prev_to, days))

    # UP 主投入（按观看分钟）
    up_seconds: dict[str, int] = {}
    for row in rows:
        name = row.get("up_name") or ""
        if not name:
            continue
        secs = row.get("video_time") or row.get("progress") or 0
        up_seconds[name] = up_seconds.get(name, 0) + max(0, int(secs))
    top_ups = [
        {"name": name, "minutes": round(secs / 60, 1)}
        for name, secs in sorted(up_seconds.items(), key=lambda kv: -kv[1])[:5]
    ]

    profile = build_profile(
        rows, tz=tz, days=days, date_from=dates[0], date_to=date_to,
        prev_rows=prev_rows, top_ups=top_ups,
    )
    payload = profile.as_dict()
    payload["narrative_md"] = render_narrative(profile)
    payload["vocab"] = all_vocab()
    payload["previous_window"] = {"from": prev_from, "to": prev_to}
    return payload


def _transcript_payload(store: Store, bvid: str) -> dict[str, Any]:
    tr = store.get_transcript(bvid) or {}
    segments = tr.get("segments") or []
    return {
        "bvid": bvid,
        "source": tr.get("source") or "none",
        "language": tr.get("language") or "",
        "chars": tr.get("chars") or 0,
        "coverage": tr.get("coverage") or 0,
        "notes": tr.get("notes") or "",
        "segments": segments,
    }


# --------------------------------------------------------------------- 任务
def _run_job(dates: list[str], do_ingest: bool, do_summarize: bool, force: bool,
             notify: bool = True) -> None:
    """后台任务：可逐日跑一个日期区间。"""
    def progress(message: str) -> None:
        STATE.log(message)

    outcomes = []
    targets = list(dates)
    try:
        from ..service import DigestService

        cfg = _load_cfg()
        cfg.ensure_dirs()
        service = DigestService(cfg, progress=progress)
        try:
            targets = targets or [service.default_date()]
            for index, target in enumerate(targets, 1):
                with STATE.lock:
                    STATE.progress = {"total": len(targets), "completed": index - 1, "current_date": target}
                progress(f"—— [{index}/{len(targets)}] {target} ——")
                outcome = {"date": target, "ok": True, "error": "", "processed": 0,
                           "skipped": 0, "failed": [], "files": {}}
                try:
                    if do_ingest:
                        asyncio.run(service.ingest(target))

                    processed = 0
                    if do_summarize:
                        if not cfg.llm.has_key:
                            STATE.log("未配置 LLM API Key：跳过 AI 总结，只做统计版日报")
                        else:
                            summary = asyncio.run(service.process_day(target, force=force))
                            processed = summary.processed
                            outcome.update(processed=processed, skipped=summary.skipped, failed=summary.failed)
                            if summary.failed or summary.stopped_by_risk:
                                outcome.update(ok=False, error="部分视频总结失败")
                            STATE.log(
                                f"总结完成 {summary.processed} 条，跳过 {summary.skipped} 条，"
                                f"失败 {len(summary.failed)} 条"
                            )
                            for item in summary.failed:
                                STATE.log(f"× {item['title'][:30]}：{item['reason']}")

                    # 有新总结时强制重算当日汇总，避免结论与数据脱节
                    result = asyncio.run(service.build_report(
                        target, force=force or processed > 0
                    ))

                    outcome["files"] = result.get("files", {})
                    if cfg.llm.has_key:
                        daily = service.store.get_daily_digest(target) or {}
                        if daily.get("status") == "partial":
                            outcome.update(ok=False, error="当日汇总未完整生成")
                    if cfg.webhook.configured and notify:
                        from ..notify.webhook import push_daily

                        push = asyncio.run(push_daily(
                            cfg.webhook, date=target,
                            stats=result.get("stats") or {},
                            analysis=result.get("analysis") or {},
                            items=result.get("push_items") or [],
                        ))
                        if not push.ok or not (200 <= push.status < 300):
                            outcome.update(ok=False, error="Webhook 推送失败")
                        STATE.log("Webhook 推送" + ("成功" if push.ok and 200 <= push.status < 300 else "失败"))

                    STATE.log(f"日报已生成：{result.get('files', {}).get('html', '')}")
                except Exception as exc:
                    outcome.update(ok=False, error=f"{target} 处理失败：{type(exc).__name__}")
                    progress(outcome["error"])
                outcomes.append(outcome)
                with STATE.lock:
                    STATE.progress = {"total": len(targets), "completed": index, "current_date": None}
                    errors = [o["error"] for o in outcomes if not o["ok"]]
                    STATE.last_result = {**outcome, "ok": not errors, "error": "；".join(errors),
                                         "dates": targets, "outcomes": list(outcomes)}
        finally:
            service.store.close()
    except Exception as exc:
        message = f"任务失败：{type(exc).__name__}"
        progress(message)
        with STATE.lock:
            STATE.last_result = {"ok": False, "error": message, "dates": targets, "outcomes": list(outcomes)}
    finally:
        with STATE.lock:
            STATE.running = False


# --------------------------------------------------------------------- HTTP
_GATEWAY_SERVER_CLASS: type | None = None
if hasattr(socketserver, "UnixStreamServer") and hasattr(socket, "AF_UNIX"):
    class _GatewayHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = False
        gateway_mode = True

    _GATEWAY_SERVER_CLASS = _GatewayHTTPServer


class Handler(BaseHTTPRequestHandler):
    server_version = "gaze"
    protocol_version = "HTTP/1.1"

    @property
    def gateway_mode(self) -> bool:
        return bool(getattr(getattr(self, "server", None), "gateway_mode", False))

    def _require_gateway_access(self) -> bool:
        """fnOS authenticates the session. The shared history is restricted to authorized accounts."""
        code, message = _gateway_access_status(self.headers)
        if code is None:
            return True
        self._error(message, code)
        return False

    def _handle_backup_create(self, body: dict[str, Any]) -> None:
        backup = _backup_module()
        admin = self._backup_admin()
        scope = str(body.get("scope") or "data").strip().lower()
        credentials = bool(body.get("credentials"))
        password = str(body.get("password") or "")
        if admin:
            allowed = ("data", "settings", "all")
        else:
            allowed = ("data",)
        if scope not in allowed:
            self._error("备份设置与凭据需要管理员权限", 403)
            return
        if credentials and not admin:
            self._error("备份凭据需要管理员权限", 403)
            return
        if STATE.running:
            self._error("有任务正在运行，请等它结束后再备份", 409)
            return
        cfg = _load_cfg()
        raw = _read_raw_config() if scope != "data" else {}
        try:
            blob = backup.create(cfg, raw, scope, credentials, password)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        stamp = datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y%m%d-%H%M%S")
        extension = "gazebak" if password else "zip"
        content_type = "application/octet-stream" if password else "application/zip"
        self._send_file(blob, f"gaze-backup-{scope}-{stamp}.{extension}", content_type)

    def _handle_backup_preview(self) -> None:
        backup = _backup_module()
        raw = self._read_raw_body(backup.MAX_ARCHIVE_BYTES)
        if raw is None:
            return
        password = urllib.parse.unquote(self.headers.get("X-Gaze-Backup-Password") or "")
        try:
            manifest, checked = backup.inspect(raw, password)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        admin = self._backup_admin()
        parts = manifest.get("parts") or []
        restorable = [p for p in parts if p != "settings" or admin]
        if not restorable:
            self._error("这份备份包含设置，需要管理员权限才能恢复", 403)
            return
        token = _issue_backup_ticket(checked, self._backup_actor())
        self._json({"ok": True, "token": token, "manifest": manifest,
                    "restorable_parts": restorable})

    def _handle_backup_restore(self, body: dict[str, Any]) -> None:
        backup = _backup_module()
        admin = self._backup_admin()
        token = str(body.get("token") or "")
        wanted = body.get("parts")
        if (not isinstance(wanted, list) or not wanted
                or any(not isinstance(part, str) or part not in (*backup.PARTS, "data") for part in wanted)):
            self._error("请选择有效的恢复范围")
            return
        if "settings" in wanted and not admin:
            self._error("恢复设置需要管理员权限", 403)
            return
        if STATE.running:
            self._error("有任务正在运行，请等它结束后再恢复", 409)
            return
        checked = _take_backup_ticket(token, self._backup_actor())
        if checked is None:
            self._error("预览已过期，请重新选择备份文件", 400)
            return
        cfg = _load_cfg()
        current = _read_raw_config() if "settings" in wanted else {}
        try:
            result = backup.restore(checked, cfg, current, _config_path(), wanted)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        except OSError:
            self._error("无法写入备份，请检查可用空间和目录权限", 500)
            return
        with STATE.lock:
            STATE.logs = []
            STATE.last_result = None
        self._json({"ok": True, "restored": list(result.restored), "skipped": list(result.skipped)})

    def _route_path(self) -> str:
        path = urllib.parse.urlparse(self.path).path
        if self.gateway_mode:
            if path == GATEWAY_PREFIX:
                return "/"
            prefix = GATEWAY_PREFIX + "/"
            if path.startswith(prefix):
                return "/" + path[len(prefix):]
            return ""
        return path

    def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
        return

    # -- 工具
    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 每个请求用独立连接：避免 keep-alive 下请求体/响应错位导致卡死
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _serve_public_asset(self, path: str) -> bool:
        """服务 /assets 下的界面资源；命中返回 True。

        ui.css / ui.js / logo 每次刷新都要重新下载就够了，但 1 MB 的 ECharts
        每次都重下明显浪费，所以统一加 ETag 与一天缓存，改动后自动失效。
        """
        if not path.startswith("/assets/"):
            return False
        name = Path(urllib.parse.unquote(path[len("/assets/"):])).name
        candidate = PACKAGE_DIR / "assets" / name
        if not name or not candidate.is_file():
            return False
        body = candidate.read_bytes()
        mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self._send_asset(200, body, mime, cache_seconds=PUBLIC_ASSET_CACHE_SEC)
        return True

    def _send_asset(self, code: int, body: bytes, content_type: str,
                    cache_seconds: int = 0) -> None:
        """静态资源响应：可给浏览器缓存（封面这类不变的内容）。"""
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache_seconds > 0 and not self.gateway_mode:
            # ETag 让 ui.css / ui.js 改了之后立刻生效，未改则走 304
            tag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if (self.headers.get("If-None-Match") or "").strip() == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", f"public, max-age={cache_seconds}")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                return
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", f"public, max-age={cache_seconds}")
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, body: bytes, filename: str, content_type: str = "application/zip") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _read_raw_body(self, limit: int) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error("请求体长度无效", 400)
            return None
        if length <= 0:
            self._error("请求体为空", 400)
            return None
        if length > limit:
            self._error("备份文件过大", 413)
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._error("请求体不完整", 400)
            return None
        return raw

    def _backup_actor(self) -> str:
        if self.gateway_mode:
            return "gateway:" + _header_values(self.headers, "X-Trim-Userid")[0]
        return "panel"

    def _backup_admin(self) -> bool:
        return (not self.gateway_mode) or _gateway_is_admin(self.headers)

    def _json(self, data: Any, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, message: str, code: int = 400) -> None:
        self._json({"ok": False, "error": message}, code)

    def _handle_session(self, path: str) -> None:
        """TCP 面板登录 / 登出。"""
        if path == "/api/logout":
            if _panel_auth_required():
                _bump_auth_epoch()
            self.send_response(200)
            self.send_header("Set-Cookie",
                             _session_cookie_header(""))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"{}")
            self.close_connection = True
            return
        client = self._client_key()
        wait = _login_blocked(client)
        if wait:
            self.send_response(429)
            self.send_header("Retry-After", str(wait))
            payload = json.dumps({"ok": False, "error": f"尝试过于频繁，请 {wait} 秒后再试"},
                                 ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        body = self._read_json()
        password = str(body.get("password") or "")
        if not _panel_auth_required():
            self._json({"ok": True, "auth_required": False})
            return
        # PBKDF2 很贵：限并发，避免并发请求把 CPU 打满
        with PBKDF2_SEMAPHORE:
            ok = _check_password(password)
        if not ok:
            _record_login_failure(client)
            self._error("口令不正确", 401)
            return
        _clear_login_failures(client)
        cookie = _session_cookie_header(_session_value())
        payload = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    timeout = CLIENT_TIMEOUT_SEC  # 慢速/挂起连接最多占线程 30 秒

    def _client_key(self) -> str:
        peer = getattr(self, "client_address", None) or ("",)
        return str(peer[0])

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except ValueError:
            raise ConfigError("请求体长度无效") from None
        if length < 0:
            raise ConfigError("请求体长度无效")
        if length > MAX_JSON_BYTES:
            raise PayloadTooLarge("请求体过大")
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ConfigError("请求体不完整")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ConfigError("请求体不是有效的 JSON") from None
        if not isinstance(body, dict):
            raise ConfigError("请求体必须是 JSON 对象")
        return body

    # -- 路由
    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    @_guard_panel_storage
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = self._route_path()
        if parsed.path == "/healthz" or path == "/healthz":
            self._json({"ok": True})
            return
        if self.gateway_mode:
            if not path:
                self._error("未找到", 404)
                return
            if not self._require_gateway_access():
                return
            if parsed.path == GATEWAY_PREFIX or path in ("/login", "/login.html"):
                self._redirect(GATEWAY_PREFIX + "/")
                return
        else:
            if path in ("/login", "/login.html"):
                self._send(200, (PACKAGE_DIR / "login.html").read_bytes(),
                           "text/html; charset=utf-8")
                return
            # 品牌资源与界面样式/脚本在登录前就要能取到（登录页的 logo、面板首屏）
            if self._serve_public_asset(path):
                return
            if not _panel_authorized(self.headers):
                if path in ("/", "/index.html"):
                    self._redirect("/login")
                    return
                self._error("未登录", 401)
                return
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                html = (PACKAGE_DIR / "ui.html").read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
                return
            if path == "/api/backup/status":
                backup = _backup_module()
                admin = self._backup_admin()
                allowed = self.gateway_mode or _panel_auth_required()
                try:
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

                    crypto = True
                except Exception:
                    crypto = False
                self._json({
                    "ok": True,
                    "allowed": allowed,
                    "reason": "" if allowed else "请先在安全设置中启用面板口令。",
                    "admin": admin,
                    "can_settings": admin,
                    "encryption_available": crypto,
                    "scopes": (["data", "settings", "all"] if admin else ["data"]) if allowed else [],
                    "max_archive_bytes": backup.MAX_ARCHIVE_BYTES,
                    "rationale": "" if admin else "设置与凭据仅限管理员备份",
                })
                return
            if path == "/api/state":
                cfg, store = _store_and_config()
                try:
                    self._json({
                        "ok": True,
                        "config": _config_payload(cfg),
                        "dates": _dates_payload(cfg, store),
                        "today": datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d"),
                        "yesterday": (datetime.now(ZoneInfo(cfg.timezone)) - timedelta(days=1)).strftime("%Y-%m-%d"),
                        "job": STATE.snapshot(),
                        "app": {
                            "name": "观己 · gaze",
                            "version": __version__,
                            "github": "https://github.com/sheetung/gaze",
                            "license": "MIT",
                        },
                    })
                finally:
                    store.close()
                return
            if path == "/api/digest":
                date = (query.get("date") or [""])[0]
                if not date:
                    self._error("缺少 date 参数")
                    return
                cfg, store = _store_and_config()
                try:
                    self._json({"ok": True, **_digest_payload(cfg, store, date)})
                finally:
                    store.close()
                return
            if path == "/api/stats":
                date_from = (query.get("from") or [""])[0]
                date_to = (query.get("to") or [""])[0]
                cfg, store = _store_and_config()
                try:
                    if not date_from or not date_to:
                        known = store.dates_with_events(1)
                        tz = ZoneInfo(cfg.timezone)
                        date_to = date_to or (known[0] if known else datetime.now(tz).strftime("%Y-%m-%d"))
                        date_from = date_from or (
                            datetime.strptime(date_to, "%Y-%m-%d") - timedelta(days=6)
                        ).strftime("%Y-%m-%d")
                    if date_from > date_to:
                        date_from, date_to = date_to, date_from
                    self._json({"ok": True, **store.stats_between(date_from, date_to)})
                finally:
                    store.close()
                return
            if path == "/api/profile":
                days_raw = (query.get("days") or ["30"])[0]
                date_to = (query.get("to") or [""])[0] or None
                try:
                    days = int(days_raw)
                except ValueError:
                    days = 30
                cfg, store = _store_and_config()
                try:
                    self._json({"ok": True, **_profile_payload(cfg, store, days=days,
                                                               date_to=date_to)})
                finally:
                    store.close()
                return
            if path == "/api/vocab":
                self._json({"ok": True, "vocab": all_vocab()})
                return
            if path == "/api/transcript":
                bvid = (query.get("bvid") or [""])[0]
                if not bvid:
                    self._error("缺少 bvid 参数")
                    return
                cfg, store = _store_and_config()
                try:
                    self._json({"ok": True, **_transcript_payload(store, bvid)})
                finally:
                    store.close()
                return
            if path == "/api/job":
                self._json({"ok": True, **STATE.snapshot()})
                return
            if path == "/api/report":
                date = (query.get("date") or [""])[0]
                cfg = _load_cfg()
                try:
                    if datetime.strptime(date, "%Y-%m-%d").date().isoformat() != date:
                        raise ValueError
                except ValueError:
                    self._error("date 必须是 YYYY-MM-DD 日期")
                    return
                target = (cfg.export_dir / f"{cfg.render.filename.format(date=date)}.html").resolve()
                if not target.is_relative_to(cfg.export_dir.resolve()):
                    self._error("日报路径超出导出目录", 400)
                    return
                if target.is_file():
                    report = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(report)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                                     "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: https: http:")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    self.wfile.write(report)
                else:
                    self._error("该日期还没有生成 HTML 日报", 404)
                return
            # 静态资源（界面样式/脚本/品牌图）
            if self._serve_public_asset(path):
                return
            if path == "/thumb":
                url = (query.get("u") or [""])[0]
                if not url:
                    self._error("缺少 u 参数", 400)
                    return
                if not _thumb_url_allowed(url):
                    self._error("不支持的图片地址", 400)
                    return
                cfg = _load_cfg()
                cached = _thumb_cache_path(cfg.cache_dir, url)
                if not cached.exists():
                    data = _fetch_thumb(url)
                    if data is None:
                        self._error("图片拉取失败", 502)
                        return
                    try:
                        cached.parent.mkdir(parents=True, exist_ok=True)
                        cached.write_bytes(data)
                    except OSError:
                        pass
                else:
                    data = cached.read_bytes()
                mime = mimetypes.guess_type(cached.name)[0] or "image/jpeg"
                self._send_asset(200, data, mime, cache_seconds=86400)
                return
            if path.startswith("/cover/"):
                cfg = _load_cfg()
                name = Path(urllib.parse.unquote(path[len("/cover/"):])).name
                candidate = cfg.cache_dir / "covers" / name
                if candidate.exists():
                    mime = mimetypes.guess_type(candidate.name)[0]
                    if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}:
                        self._error("不支持的封面格式", 404)
                        return
                    self._send(200, candidate.read_bytes(), mime)
                    return
            self._error("未找到", 404)
        except ConfigError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover - 兜底
            # 把真实原因打到 stderr，方便在容器日志/终端里定位
            print("[ERROR] " + traceback.format_exc(limit=6), flush=True)
            self._error(f"服务端错误：{exc}", 500)

    @_guard_panel_storage
    def do_POST(self) -> None:  # noqa: N802
        route = self._route_path()
        if self.gateway_mode and not route:
            self._error("未找到", 404)
            return
        path = route
        if self.gateway_mode:
            if not self._require_gateway_access():
                return
            if path in ("/api/login", "/api/logout"):
                self._error("登录与退出由 fnOS 管理", 405)
                return
        elif path in ("/api/login", "/api/logout"):
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                # 跨站表单发不出 application/json，这一条就足以挡掉 CSRF；
                # 同时不清除 Origin 校验，避免再次误伤飞牛 App 的内嵌 WebView。
                self._error("仅接受 application/json 请求", 415)
                return
            try:
                self._handle_session(path)
            except PayloadTooLarge:
                self._error("请求体过大", 413)
            except ConfigError as exc:
                self._error(str(exc), 400)
            return
        elif not _panel_authorized(self.headers):
            self._error("未登录", 401)
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if path.startswith("/api/backup/") and not (self.gateway_mode or _panel_auth_required()):
            self._error("请先在安全设置中启用面板口令", 403)
            return
        if path == "/api/backup/preview":
            if content_type != "application/octet-stream":
                self._error("请选择备份文件", 415)
                return
            if not _PREVIEW_LOCK.acquire(blocking=False):
                self._error("另一个备份正在校验", 409)
                return
            try:
                self._handle_backup_preview()
            finally:
                _PREVIEW_LOCK.release()
            return
        if content_type != "application/json":
            self._error("仅接受 application/json 请求", 415)
            return
        try:
            body = self._read_json()
            if path == "/api/backup/create":
                self._handle_backup_create(body)
                return
            if path == "/api/backup/restore":
                self._handle_backup_restore(body)
                return
            if path == "/api/config":
                before = _load_cfg()
                before_bind = (before.allow_lan, before.web_port)
                _apply_settings(body, before)
                cfg, store = _store_and_config()
                try:
                    after_bind = (cfg.allow_lan, cfg.web_port)
                    restarting = (after_bind != before_bind and _SUPERVISED
                                  and not _GATEWAY_MODE)
                    host = "0.0.0.0" if cfg.allow_lan else "127.0.0.1"
                    payload = {
                        "ok": True,
                        "config": _config_payload(cfg),
                        "restarting": restarting,
                        "restart_url": (GATEWAY_PREFIX + "/" if _GATEWAY_MODE
                                        else f"http://127.0.0.1:{cfg.web_port}"),
                    }
                    if restarting:
                        payload["restart_host"] = host
                        payload["restart_port"] = cfg.web_port
                        request_restart()
                    self._json(payload)
                finally:
                    store.close()
                return
            if path == "/api/llm/models":
                # 注意：body 已在 do_POST 开头读过，这里直接复用；
                # 再调一次 _read_json() 会因无字节可读而永久阻塞。

                cfg = _load_cfg()
                try:
                    base, key = _pick_scan_credentials(
                        requested_base=str(body.get("base_url") or ""), submitted_key=str(body.get("api_key") or ""),
                        saved_base=cfg.llm.base_url, saved_key=cfg.llm.api_key,
                    )
                except ValueError as exc:
                    self._error(str(exc))
                    return
                if urllib.parse.urlsplit(base).scheme not in ("http", "https"):
                    self._error("Base URL 必须是 HTTP(S) 地址")
                    return
                url = base + "/models"
                request = urllib.request.Request(
                    url, headers={"Authorization": f"Bearer {key}"}
                )
                # 本地/回环地址必须绕开系统代理，否则会把 127.0.0.1 交给代理去解析
                host = (urllib.parse.urlparse(url).hostname or "").lower()
                try:
                    handlers = [_NoRedirect()]
                    if host in ("127.0.0.1", "localhost", "::1"):
                        handlers.append(urllib.request.ProxyHandler({}))
                    with urllib.request.build_opener(*handlers).open(request, timeout=15) as resp:
                        raw_bytes = resp.read()
                except urllib.error.HTTPError as exc:
                    exc.close()
                    if exc.code == 401:
                        self._error("鉴权失败（HTTP 401）：请检查 API Key")
                    elif 300 <= exc.code < 400:
                        self._error("已阻止重定向，请填写最终 Base URL")
                    else:
                        self._error(f"上游返回 HTTP {exc.code}")
                    return
                except Exception as exc:
                    self._error(f"连接失败：{type(exc).__name__}")
                    return

                try:
                    payload = json.loads(raw_bytes.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._error("返回不是 JSON，可能不是 OpenAI 兼容端点")
                    return

                models = _extract_models(payload)
                if not models:
                    self._error("端点没有返回任何模型")
                    return

                vision_hints = [m for m in models if any(
                    k in m.lower() for k in ("vl", "vision", "4o", "omni", "gemini", "glm-4v")
                )]
                self._json({"ok": True, "models": models, "count": len(models),
                            "vision_candidates": vision_hints})
                return
            if path == "/api/webhook/test":
                from ..notify.feishu import normalize_url
                from ..notify.webhook import build_message, detect_format, send

                saved = _load_cfg().webhook
                url = normalize_url(_submitted_credential(body.get("url"))) or saved.url
                hook = WebhookSettings(
                    enabled=True, url=url,
                    format=detect_format(url) or str(body.get("format") or saved.format).lower(),
                    secret=_resolve_webhook_test_secret(submitted=body.get("secret"), test_url=url, saved=saved),
                    mode="summary", timeout=saved.timeout,
                )
                if not hook.url:
                    self._error("请先填写 Webhook 地址")
                    return
                title, text = build_message(
                    date="示例日期", stats={"video_count": 0, "total_minutes": 0},
                    analysis={"insights": [{"type": "测试", "text": "这是一条来自 gaze 的测试消息，收到即说明配置正确。"}]},
                )
                try:
                    result = asyncio.run(send(hook, title=title, text=text))
                    # 上游文本与异常信息可能带完整凭据地址，只返回状态，不回显内容
                    ok = result.ok and 200 <= result.status < 300
                    payload_out = {"ok": ok, "status": result.status, "format": hook.format,
                                   "detail": "ok" if ok else "推送失败，请检查地址、加签和接收端状态"}
                except Exception:
                    payload_out = {"ok": False, "status": 0, "detail": "无法发送，请检查 Webhook 配置",
                                   "format": hook.format}
                self._json({"ok": True, "result": payload_out})
                return
            if path == "/api/run":
                try:
                    dates, skipped, defaulted = _prepare_run_dates(body, _load_cfg())
                except ValueError as exc:
                    self._error(str(exc))
                    return
                args = (dates, bool(body.get("ingest", True)), bool(body.get("summarize", True)),
                        bool(body.get("force", False)), bool(body.get("notify", len(dates) <= 1)))
                with STATE.lock:
                    busy = STATE.running
                    if not busy:
                        STATE.running = True
                        STATE.logs = []
                        STATE.last_result = None
                        STATE.progress = {"total": len(dates), "completed": 0, "current_date": None}
                if busy:
                    self._error("已有任务在运行", 409)
                    return
                try:
                    threading.Thread(target=_run_job, args=args, daemon=True).start()
                except Exception:
                    with STATE.lock:
                        STATE.running = False
                        STATE.last_result = {"ok": False, "error": "任务线程未启动", "dates": dates, "outcomes": []}
                    self._error("任务线程未启动，请稍后重试", 500)
                    return
                self._json({"ok": True, "started": True, "dates": dates,
                            "skipped_future": skipped, "default_date": defaulted})
                return
            self._error("未找到", 404)
        except PayloadTooLarge:
            self._error("请求体过大", 413)
        except ConfigError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover
            print("[ERROR] " + traceback.format_exc(limit=6), flush=True)
            self._error(f"服务端错误：{exc}", 500)


def _announce(host: str, port: int) -> None:
    if host in ("127.0.0.1", "localhost"):
        print(f"gaze 面板已启动：http://127.0.0.1:{port}", flush=True)
        print("监听范围：仅本机。可在设置里开启「允许局域网访问」，保存后会自动重启生效。", flush=True)
    else:
        print(f"gaze 面板已启动：http://{host}:{port}", flush=True)
        for ip in _local_ipv4():
            print(f"  局域网访问： http://{ip}:{port}", flush=True)
        if _panel_token():
            print("面板已开启访问口令；远程访问请使用可信 HTTPS 代理。", flush=True)
        else:
            print("警告：面板没有登录鉴权，且含 Cookie / API Key 配置，请只在可信网络下开启。", flush=True)


def _gateway_socket_arg_from_env() -> str | None:
    raw = os.environ.get("GAZE_GATEWAY_SOCKET")
    if raw is None:
        return None
    if not Path(raw).is_absolute():
        raise SystemExit("GAZE_GATEWAY_SOCKET 必须是绝对路径")
    return raw


def _unlink_same_socket(path: Path, owned: os.stat_result) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(current.st_mode) and os.path.samestat(current, owned):
        path.unlink()


def _check_gateway_directory(parent: os.stat_result) -> None:
    import grp
    import pwd

    uid = os.geteuid()
    trusted = parent.st_uid in (0, uid) and not parent.st_mode & stat.S_IWOTH
    if trusted and parent.st_mode & stat.S_IWGRP:
        # fnOS gives the gaze account AppUsers as its primary group. Only the
        # dedicated package group declared in config/privilege may also write.
        try:
            trusted = (pwd.getpwuid(uid).pw_name == "gaze"
                       and grp.getgrnam("gaze").gr_gid == parent.st_gid
                       and parent.st_gid in {os.getegid(), *os.getgroups()})
        except KeyError:
            trusted = False
    if not trusted:
        raise SystemExit(f"网关 socket 目录权限不受信任：mode={stat.S_IMODE(parent.st_mode):04o} "
                         f"uid={parent.st_uid} gid={parent.st_gid}，服务 uid={uid}。"
                         "仅允许 root 或包用户拥有目录，组写权限仅限 gaze 专用组。")


def _serve_gateway(socket_path: str) -> None:
    # The package directory is trusted. Lock its inode across stale cleanup, bind
    # and serving so a concurrent start cannot unlink another instance's socket.
    if _GATEWAY_SERVER_CLASS is None:
        raise SystemExit("当前平台不支持 fnOS Unix socket")
    import fcntl

    global _GATEWAY_MODE
    path = Path(socket_path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _check_gateway_directory(os.fstat(directory))
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            existing = path.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise SystemExit("拒绝覆盖非 socket 或不属于本应用的 socket")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(socket_path)
                except ConnectionRefusedError:
                    _unlink_same_socket(path, existing)
                else:
                    raise SystemExit("网关 socket 已在使用")
        mask = os.umask(0o177)
        try:
            server = _GATEWAY_SERVER_CLASS(socket_path, Handler)
        finally:
            os.umask(mask)
        owned = path.lstat()
        try:
            _GATEWAY_MODE = True
            print(f"gaze fnOS 网关：{GATEWAY_PREFIX}/ → {socket_path}", flush=True)
            server.serve_forever()
        finally:
            _GATEWAY_MODE = False
            server.server_close()
            _unlink_same_socket(path, owned)
    finally:
        os.close(directory)


def serve(host: str = "127.0.0.1", port: int = 8787, data_dir: str | None = None) -> None:
    """启动面板；GAZE_GATEWAY_SOCKET 设置时使用 fnOS Unix socket。"""
    global _DATA_DIR_OVERRIDE, _BOUND_HOST, _BOUND_PORT, _SUPERVISED

    if data_dir:
        _DATA_DIR_OVERRIDE = str(Path(data_dir).resolve())
    gateway_socket = _gateway_socket_arg_from_env()
    if gateway_socket is None and _panel_auth_required() and not (
            _panel_token() or _config_password_enabled()):
        raise SystemExit("GAZE_REQUIRE_PANEL_AUTH 已启用，但未设置 GAZE_PANEL_TOKEN 或面板口令")
    if gateway_socket:
        # SIGTERM from the package supervisor should unwind socket ownership.
        def terminate(signum, frame):
            raise SystemExit(0)

        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            _serve_gateway(gateway_socket)
        finally:
            signal.signal(signal.SIGTERM, previous)
        return
    _SUPERVISED = True
    current = (host, port)
    last_good = (host, port)

    try:
        while True:
            bind_host, bind_port = current
            try:
                httpd = ThreadingHTTPServer((bind_host, bind_port), Handler)
            except OSError as exc:
                if (bind_host, bind_port) == last_good:
                    raise
                print(f"× 无法绑定 {bind_host}:{bind_port}（{exc}），回退到 "
                      f"{last_good[0]}:{last_good[1]}", flush=True)
                current = last_good
                continue

            last_good = (bind_host, bind_port)
            _BOUND_HOST, _BOUND_PORT = bind_host, bind_port
            _RESTART_EVENT.clear()
            _announce(bind_host, bind_port)

            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            _RESTART_EVENT.wait()          # 阻塞，直到有人请求重启

            httpd.shutdown()
            httpd.server_close()
            worker.join(timeout=5)

            cfg = _load_cfg()
            current = ("0.0.0.0" if cfg.allow_lan else "127.0.0.1", cfg.web_port)
            print(f"配置已变更，正在重启面板 → {current[0]}:{current[1]} …", flush=True)
    except KeyboardInterrupt:
        print("\n已停止。", flush=True)
