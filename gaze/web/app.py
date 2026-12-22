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
import gzip
import hashlib
import binascii
import hmac
import ipaddress
import json
import os
import mimetypes
import signal
import socket
import socketserver
import ssl
import stat
import sys
import threading
import time
import sqlite3
from collections import Counter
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
from . import diagnostics
from ..progress import ProgressEvent, safe_error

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

_GZIP_TYPES = ("text/", "application/javascript", "text/javascript", "application/json", "image/svg+xml")
_GZIP_CACHE: dict[str, bytes] = {}
_GZIP_CACHE_LOCK = threading.Lock()


def _should_gzip(headers: Any, content_type: str, size: int) -> bool:
    if size < 1024:
        return False
    ae = (headers.get("Accept-Encoding") or "").lower()
    if "gzip" not in ae:
        return False
    ct = content_type.split(";", 1)[0].strip().lower()
    return ct.startswith(_GZIP_TYPES)


def _gzip_bytes(key: str, body: bytes) -> bytes:
    with _GZIP_CACHE_LOCK:
        cached = _GZIP_CACHE.get(key)
    if cached is not None:
        return cached
    compressed = gzip.compress(body, compresslevel=6)
    with _GZIP_CACHE_LOCK:
        if len(_GZIP_CACHE) >= 64:
            _GZIP_CACHE.clear()
        _GZIP_CACHE[key] = compressed
    return compressed


_ASSET_VERSIONS: dict[str, tuple[int, int, str]] = {}
_ASSET_VER_LOCK = threading.Lock()


def _asset_version(name: str) -> str:
    """为前端静态资源生成基于内容哈希的短版本号，升级后避免命中旧缓存。"""
    path = PACKAGE_DIR / "assets" / name
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    with _ASSET_VER_LOCK:
        cached = _ASSET_VERSIONS.get(name)
        if cached and cached[:2] == key:
            return cached[2]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    with _ASSET_VER_LOCK:
        _ASSET_VERSIONS[name] = (key[0], key[1], digest)
    return digest


def _render_ui_html() -> bytes:
    """为 ui.html 注入静态资源版本参数，保持磁盘骨架不变并防止升级后加载旧脚本/样式。"""
    html = (PACKAGE_DIR / "ui.html").read_text(encoding="utf-8")
    css_ver = _asset_version("ui.css")
    js_ver = _asset_version("ui.js")
    if css_ver:
        html = html.replace('href="./assets/ui.css"', f'href="./assets/ui.css?v={css_ver}"', 1)
    if js_ver:
        html = html.replace('src="./assets/ui.js"', f'src="./assets/ui.js?v={js_ver}"', 1)
    return html.encode("utf-8")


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


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_THUMB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _ip_allowed_for_thumb(addr: str) -> bool:
    """拒绝内网/回环/保留地址，仅对已通过 B 站白名单的域名放行透明代理 Fake-IP 段。"""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
        return True
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        return False
    return True


def _thumb_ssl_context() -> ssl.SSLContext:
    """优先使用 certifi CA 束，避免 fnOS 独立 python312 缺系统根证书导致握手失败。"""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _thumb_target_safe(url: str) -> bool:
    """解析后的主机必须仍是 B 站图床，且不能落在内网/回环/元数据地址。"""
    if not _thumb_url_allowed(url):
        return False

    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        if not _ip_allowed_for_thumb(addr):
            return False
    return True


def _detect_image_mime(data: bytes, url: str = "") -> str:
    """按图片字节魔数识别真实 MIME，避免 .img 缓存扩展名在 Linux 被判为磁盘镜像。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"mif1"):
        return "image/avif"
    if url:
        guessed = mimetypes.guess_type(urllib.parse.urlsplit(url).path)[0]
        if guessed and guessed.startswith("image/"):
            return guessed
    return "image/jpeg"


def _fetch_thumb(url: str) -> bytes | None:
    """同步拉取封面；失败返回 None（前端会退回占位）。

    只允许 B 站图床，且禁止跟随 30x 跳转——否则一个被劫持的图床域名就能把
    请求引到内网或云元数据地址上；遇到 http:// 封面优先直连 https:// 避免 301。
    """
    candidates = [f"https://{url[7:]}", url] if url.lower().startswith("http://") else [url]
    opener = urllib.request.build_opener(
        _NoRedirect,
        urllib.request.HTTPSHandler(context=_thumb_ssl_context()),
    )
    last_reason = ""
    for candidate in candidates:
        if not _thumb_target_safe(candidate):
            last_reason = "unsafe-ip"
            continue
        req = urllib.request.Request(candidate, headers={
            "User-Agent": _THUMB_USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
        })
        try:
            with opener.open(req, timeout=12) as resp:
                if resp.status != 200 or not _thumb_target_safe(resp.geturl()):
                    last_reason = f"status-{resp.status}"
                    continue
                data = resp.read(THUMB_MAX_BYTES + 1)
        except Exception as exc:
            last_reason = type(exc).__name__
            continue
        if data and len(data) <= THUMB_MAX_BYTES:
            return data
        last_reason = "empty-or-too-large"
    host = urllib.parse.urlsplit(url).hostname or "-"
    print(f"[WARN] /thumb 拉取失败 host={host} reason={last_reason or 'unknown'}", file=sys.stderr, flush=True)
    return None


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


def _session_mac(expires: int) -> str:
    auth = _web_auth_settings()
    material = f"{auth.get('auth_salt', '')}:{auth.get('auth_hash', '')}:{auth.get('auth_epoch', 0)}"
    return hmac.new(_session_secret().encode("utf-8"),
                    f"{material}|{expires}".encode("utf-8"), hashlib.sha256).hexdigest()


def _session_value(expires: int | None = None) -> str:
    """当前应下发的 cookie 值。

    与口令哈希、登出纪元一起派生：改口令或点「退出登录」都会让旧 cookie 失效。
    """
    exp = int(time.time()) + SESSION_DAYS * 86400 if expires is None else int(expires)
    return f"{exp}.{_session_mac(exp)}"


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
        expected_mac = _session_mac(expires)
        return hmac.compare_digest(mac, expected_mac)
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
        self.lock = threading.RLock()
        self.running = False
        self.cancel_event = threading.Event()
        self.source = 'manual'
        self.progress = {"total": 0, "completed": 0, "current_date": None}
        self.logs: list[str] = []
        self.last_result: dict[str, Any] | None = None
        self.journal: diagnostics.Journal | None = None
        self.run_id: int | None = None
        self.log_revision = 0
        self.log_warning = ''
        self.stats = Counter()
        self._secrets = ()
        self._tz = None

    def history(self, cfg: Config) -> diagnostics.Journal:
        # 与面板数据目录绑定，避免在切换数据目录后读到旧记录。
        if not self.journal or self.journal.path.parent != cfg.data_dir:
            self.journal = diagnostics.Journal(cfg.data_dir)
        return self.journal

    def begin(self, cfg, dates, force, source='manual') -> bool:
        with self.lock:
            if self.running:
                return False
            self._tz = ZoneInfo(cfg.timezone)
            environment, self._secrets = diagnostics.context(cfg, _GATEWAY_MODE, force)
            self.running = True
            self.source = source
            self.cancel_event.clear()
            self.logs = []
            self.stats.clear()
            self.last_result = None
            self.progress = {'total': len(dates), 'completed': 0, 'current_date': None}
            self.log_warning = ''
            try:
                self.run_id = self.history(cfg).start(cfg, dates, source, environment)
            except (OSError, sqlite3.Error):
                self.run_id = None
                self.log_warning = '无法保存本次日志，请检查数据目录权限和磁盘空间。'
            self.note(('定时' if source == 'scheduled' else '手动') + '任务开始')
            return True

    def record_status(self, status):
        with self.lock:
            if self.run_id is not None:
                try:
                    self.journal.update(self.run_id, status, self.stats)
                except (OSError, sqlite3.Error):
                    self.log_warning = '日志未完整保存，请检查磁盘空间。'
            self.log_revision += 1

    def finish(self, status):
        with self.lock:
            self.note('任务' + diagnostics.STATUS[status], 'ERROR' if status == 'failed' else
                      'WARN' if status in ('cancelled', 'partial', 'skipped') else 'INFO')
            self.record_status(status)
            self.run_id = None
            self._secrets = ()
            self.source = 'manual'
            self.running = False
            self.cancel_event.clear()

    def note(self, text, level='INFO', stage='任务'):
        """仅接受固定文案和已校验的数值、日期，不传递外部原文。"""
        self.log(ProgressEvent(text, safe=text, stage=stage, level=level))

    def request_cancel(self) -> None:
        with self.lock:
            if self.running and not self.cancel_event.is_set():
                self.cancel_event.set()
                self.note("已请求停止任务，等待当前请求收尾…", 'WARN')

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def log(self, message: str) -> None:
        with self.lock:
            stamp = datetime.now(self._tz).strftime("%H:%M:%S")
            level = getattr(message, 'level', 'INFO')
            item = getattr(message, 'item', '')
            stage = getattr(message, 'stage', '任务')
            prefix = f'[{stamp}] [{level}] ' + (f'[{item}] ' if item else '') + f'[{stage}] '
            local = prefix + diagnostics.clean(str(message), self._secrets)
            self.logs.append(local)
            self.log_revision += 1
            if self.run_id is not None:
                safe = message.safe if isinstance(message, ProgressEvent) else '已省略非结构化消息'
                try:
                    self.journal.append(self.run_id, level, local, prefix + diagnostics.clean(safe, self._secrets))
                except (OSError, sqlite3.Error):
                    self.log_warning = '日志未完整保存，请检查磁盘空间。'
            if len(self.logs) > 400:
                del self.logs[:-400]

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "cancelling": self.running and self.cancel_event.is_set(),
                "logs": list(self.logs[-120:]),
                "log_revision": self.log_revision,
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
            "sampling_profile": cfg.vision.sampling_profile,
            "max_frames": cfg.vision.max_frames,
            "min_interval_sec": cfg.vision.min_interval_sec,
            "scene_detect": cfg.vision.scene_detect,
            "frames_per_request": cfg.vision.frames_per_request,
            "deduplicate": cfg.vision.deduplicate,
            "crop_black_bars": cfg.vision.crop_black_bars,
            "frame_long_edge": cfg.vision.frame_long_edge,
        },
        "digest": {
            "window": cfg.digest.window,
            "max_videos_per_day": cfg.digest.max_videos_per_day,
            "skip_under_sec": cfg.digest.skip_under_sec,
            "skip_watched_under_sec": cfg.digest.skip_watched_under_sec,
            "include_trend": cfg.digest.include_trend,
            "trend_days": cfg.digest.trend_days,
            "merge_repeats": cfg.digest.merge_repeats,
        },
        "render": {
            "formats": cfg.render.formats,
            "filename": cfg.render.filename,
            "render_html": "html" in [f.lower() for f in (cfg.render.formats or [])],
        },
        "schedule": {
            "enabled": cfg.schedule.enabled,
            "time": cfg.schedule.time,
            "days": list(cfg.schedule.days),
            "target": cfg.schedule.target,
            "notify": cfg.schedule.notify,
            "catch_up": cfg.schedule.catch_up,
        },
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
    if "sampling_profile" in vision:
        profile = vision["sampling_profile"]
        if profile not in ("economy", "balanced", "detailed", "custom"):
            raise ConfigError("请选择有效的采样精度")
        put("vision", "sampling_profile", profile)
    for key in ("enabled", "scene_detect", "deduplicate", "crop_black_bars"):
        if key in vision:
            put("vision", key, bool(vision[key]))
    if vision.get("max_frames") is not None:
        put("vision", "max_frames", max(1, min(2000, int(vision["max_frames"]))))
    if vision.get("min_interval_sec") is not None:
        put("vision", "min_interval_sec", max(1, int(vision["min_interval_sec"])))
    if vision.get("frames_per_request") is not None:
        put("vision", "frames_per_request", max(1, min(128, int(vision["frames_per_request"]))))
    if vision.get("frame_long_edge") is not None:
        put("vision", "frame_long_edge", max(256, int(vision["frame_long_edge"])))

    digest = body.get("digest") or {}
    for key in ("window", "filename"):
        if digest.get(key):
            put("digest", key, str(digest[key]))
    if digest.get("max_videos_per_day") is not None:
        put("digest", "max_videos_per_day", int(digest["max_videos_per_day"]))
    if digest.get("skip_under_sec") is not None:
        put("digest", "skip_under_sec", max(0, int(digest["skip_under_sec"])))
    if digest.get("skip_watched_under_sec") is not None:
        put("digest", "skip_watched_under_sec", max(0, int(digest["skip_watched_under_sec"])))
    if digest.get("include_trend") is not None:
        put("digest", "include_trend", bool(digest["include_trend"]))

    render_in = body.get("render") or {}
    if "render_html" in render_in:
        want_html = bool(render_in["render_html"])
        cur_formats = [str(f).lower() for f in (raw.get("render", {}).get("formats") or current.render.formats or ["markdown"])]
        base_formats = [f for f in cur_formats if f != "html"]
        if not base_formats:
            base_formats = ["markdown"]
        if want_html:
            base_formats.append("html")
        put("render", "formats", base_formats)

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

    schedule = body.get("schedule") or {}
    if schedule:
        from ..scheduler import normalize_days, parse_time_of_day

        if "enabled" in schedule:
            put("schedule", "enabled", bool(schedule["enabled"]))
        if schedule.get("time") is not None:
            value = str(schedule["time"]).strip()
            try:
                parse_time_of_day(value)
            except ValueError:
                raise ConfigError("触发时间格式应为 HH:MM（24 小时制，如 08:00）") from None
            put("schedule", "time", value)
        if "days" in schedule:
            raw_days = schedule.get("days")
            if raw_days is None:
                raw_days = []
            if not isinstance(raw_days, list):
                raise ConfigError("星期筛选格式不正确")
            put("schedule", "days", normalize_days(raw_days))
        if schedule.get("target"):
            target = str(schedule["target"]).strip().lower()
            if target not in ("yesterday", "today"):
                raise ConfigError("定时任务目标只能是昨日或今日")
            put("schedule", "target", target)
        for key in ("notify", "catch_up"):
            if key in schedule:
                put("schedule", key, bool(schedule[key]))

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

    GENERAL_KEYS = ("general", "transcript", "privacy", "web", "webhook", "schedule")
    if "general" in raw and "data_dir" in raw.get("general", {}):
        pass  # 数据目录不从 Web 改，避免中途迁移
    for section in GENERAL_KEYS:
        raw.setdefault(section, {})

    _write_config(raw)
    return raw


# --------------------------------------------------------------------- 数据
_VISION_ENV_CACHE: dict[str, Any] = {"at": 0.0, "key": None, "value": None}
_VISION_ENV_LOCK = threading.Lock()
_VISION_ENV_TTL = 30.0


def _vision_environment() -> dict[str, Any]:
    """画面采样能不能用：ffmpeg 在哪、视频来源配了没。

    面板要能直接回答「我明明装了 ffmpeg 为什么取不到帧」。探测一次 ffmpeg
    ``-version`` 有点贵，按配置缓存 30 秒。
    """
    from ..vision.env import describe_vision_environment

    cfg = _load_cfg()
    vision = cfg.vision
    key = (vision.enabled, vision.video_dir, vision.video_cmd, vision.ffmpeg)
    now = time.monotonic()
    with _VISION_ENV_LOCK:
        cached = _VISION_ENV_CACHE
        if cached["value"] is not None and cached["key"] == key and now - cached["at"] < _VISION_ENV_TTL:
            return dict(cached["value"])
    info = describe_vision_environment(vision, cfg.bilibili)
    with _VISION_ENV_LOCK:
        _VISION_ENV_CACHE.update({"at": now, "key": key, "value": dict(info)})
    return info


def _store_and_config() -> tuple[Config, Store]:
    cfg = _load_cfg()
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    # 确保当天有记录时也在日期列表里，切视图时能立即打开当日日报。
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
            "/api/backup/create", "/api/backup/restore", "/api/storage/clear", "/api/storage/retention",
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
    today = datetime.now(ZoneInfo(cfg.timezone)).strftime('%Y-%m-%d')
    known = store.dates_with_events(60)
    if today not in known and store.events_for_date(today):
        known = [today, *known]
    out: list[dict[str, Any]] = []
    for date in known:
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
            "has_frames": bool((digest.get('visual') or {}).get('frame_count')),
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
        "text": "" if segments else (tr.get("text") or ""),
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
        service.keep_explicit_export = False
        scheduled = STATE.source == 'scheduled'
        push_day = _now_local(cfg).date().isoformat() if scheduled else None
        if hasattr(service, "_cancel_check"):
            service._cancel_check = STATE.is_cancelled
        try:
            targets = targets or [service.default_date()]
            for index, target in enumerate(targets, 1):
                if STATE.is_cancelled():
                    break
                with STATE.lock:
                    STATE.progress = {"total": len(targets), "completed": index - 1, "current_date": target}
                STATE.note(f"—— [{index}/{len(targets)}] {target} ——")
                outcome = {"date": target, "ok": True, "error": "", "processed": 0,
                           "skipped": 0, "failed": [], "files": {}}
                # 先初始化，抓取阶段就失败时后续判断不会因未绑定变量而再抛异常。
                processed = 0
                cancelled_mid = False
                broken_mid = ""
                fatal = False
                stage = '抓取'
                risk_stop = False
                try:
                    if do_ingest and not STATE.is_cancelled():
                        STATE.note('正在获取观看记录', stage=stage)
                        asyncio.run(service.ingest(target))

                    if do_summarize and not STATE.is_cancelled():
                        stage = '总结'
                        if not cfg.llm.has_key:
                            STATE.note('未配置模型密钥，只生成统计版日报', 'WARN', stage)
                        else:
                            summary = asyncio.run(service.process_day(target, force=force))
                            processed = summary.processed
                            STATE.stats.update({'观看记录': summary.watched, '总结成功': processed - summary.degraded,
                                                '跳过': summary.skipped, '降级': summary.degraded, '失败': len(summary.failed)})
                            STATE.record_status('running')
                            cancelled_mid = summary.cancelled
                            risk_stop = summary.stopped_by_risk
                            broken_mid = summary.circuit_broken
                            outcome.update(processed=processed, skipped=summary.skipped,
                                           failed=[{'bvid': f.get('bvid'), 'title': f.get('title'),
                                                    'reason': '处理失败，详见运行日志'} for f in summary.failed])
                            if summary.failed or summary.stopped_by_risk:
                                outcome.update(ok=False, error="部分视频总结失败")
                            if broken_mid:
                                outcome.update(ok=False, error='连续失败已触发熔断，请查看运行日志')
                            if cancelled_mid or STATE.is_cancelled():
                                outcome.update(ok=False, error="已手动停止")

                    # 有新总结时强制重算当日汇总；若手动停止则保留现状直接退出
                    if not STATE.is_cancelled() and not cancelled_mid and not risk_stop:
                        stage = '日报'
                        result = asyncio.run(service.build_report(
                            target, force=force or processed > 0
                        ))

                        outcome["files"] = result.get("files", {})
                        if cfg.llm.has_key:
                            daily = service.store.get_daily_digest(target) or {}
                            if daily.get("status") == "partial":
                                outcome.update(ok=False, error="当日汇总未完整生成")
                                STATE.note('当日汇总未完整生成', 'WARN', '概览')
                        send_hook = cfg.webhook.configured and notify
                        if send_hook and scheduled:
                            # 按触发日和日报日期去重，手动推送不读写该记录。
                            push_key = f'scheduled_push:{target}'
                            if service.store.get_meta(push_key) == push_day:
                                send_hook = False
                                STATE.note('该日报今天已定时推送，跳过重复发送', stage='推送')
                        if send_hook:
                            stage = '推送'
                            from ..notify.webhook import push_daily

                            push = asyncio.run(push_daily(
                                cfg.webhook, date=target,
                                stats=result.get("stats") or {},
                                analysis=result.get("analysis") or {},
                                items=result.get("push_items") or [],
                            ))
                            if not push.ok or not (200 <= push.status < 300):
                                outcome.update(ok=False, error="Webhook 推送失败")
                                STATE.note('Webhook 推送失败', 'ERROR', stage)
                            else:
                                if scheduled:
                                    # 即使概览或单条总结部分失败，也要立即记录已送达。
                                    service.store.set_meta(push_key, push_day)
                                STATE.note('Webhook 推送成功', stage=stage)
                except Exception as exc:
                    outcome.update(ok=False, error=f"{target} 处理失败：{safe_error(exc)}")
                    from ..core.media import ProviderStop
                    risk_stop = isinstance(exc, ProviderStop)
                    STATE.note(outcome['error'], 'ERROR', stage)
                    # 登录失效重试也没用，直接停止剩余日期，避免反复撞同一个错误。
                    fatal = bool(getattr(exc, 'auth_failed', False))
                outcomes.append(outcome)
                with STATE.lock:
                    STATE.progress = {"total": len(targets), "completed": index, "current_date": None}
                    errors = [o["error"] for o in outcomes if not o["ok"]]
                    STATE.last_result = {**outcome, "ok": not errors, "error": "；".join(errors),
                                         "dates": targets, "outcomes": list(outcomes)}
                if fatal:
                    STATE.note('登录状态无效，已停止后面的日期。请更新 Cookie（SESSDATA）后重新开始', 'ERROR')
                    break
                if STATE.is_cancelled() or cancelled_mid or risk_stop:
                    break
        finally:
            service.store.close()
    except Exception as exc:
        message = f"任务失败：{safe_error(exc)}"
        STATE.note(message, 'ERROR')
        with STATE.lock:
            STATE.last_result = {"ok": False, "error": message, "dates": targets, "outcomes": list(outcomes)}
    finally:
        with STATE.lock:
            if STATE.is_cancelled():
                status = 'cancelled'
                if STATE.last_result is not None:
                    STATE.last_result.update(ok=False, error='已手动停止')
            elif (STATE.last_result or {}).get('ok'):
                status = 'partial' if STATE.stats['降级'] else 'success'
            else:
                status = 'partial' if any(o['ok'] or o['processed'] for o in outcomes) else 'failed'
            STATE.finish(status)


# ---------------- 定时任务
_SCHEDULED_MARKER_KEY = "last_scheduled_key"
SCHEDULER: Any = None


def _has_daily_digest(store: Store, date: str) -> bool:
    daily = store.get_daily_digest(date)
    if not daily:
        return False
    return bool(daily.get("overview_md")) or daily.get("status") == "done"


def _scheduled_target(cfg: Config, settings: Any) -> str:
    from ..scheduler import target_date_for

    return target_date_for(_now_local(cfg), settings, ZoneInfo(cfg.timezone))


def _now_local(cfg: Config) -> datetime:
    try:
        return datetime.now(ZoneInfo(cfg.timezone))
    except Exception:
        return datetime.now()


def _scheduled_runner(settings: Any, reason: str) -> dict[str, Any]:
    """定时线程里真正执行的一次任务。

    ``reason`` 为 ``"schedule"``（到点）或 ``"catch_up"``（启动补跑）。
    所有前置检查都在这里做：并发锁、凭据、当日是否已生成过。
    """
    cfg = _load_cfg()
    cfg.ensure_dirs()
    target = _scheduled_target(cfg, settings)
    marker = f"{target}:{settings.target}"

    def skipped(message):
        with STATE.lock:
            if STATE.running:
                STATE.note('定时任务跳过：已有任务正在运行', 'WARN')
            else:
                STATE.begin(cfg, [target], False, 'scheduled')
                STATE.note('定时任务跳过：' + message, 'WARN')
                STATE.finish('skipped')
        return {'status': 'skipped', 'error': message}

    with STATE.lock:
        busy = STATE.running
    if busy:
        return skipped('已有任务正在运行')
    if not cfg.bilibili.has_login:
        return skipped('未配置 B 站 SESSDATA')
    if not cfg.llm.has_key:
        return skipped('未配置 LLM API Key')

    store = Store(cfg.db_path)
    try:
        if store.get_meta(_SCHEDULED_MARKER_KEY) == marker:
            return skipped(f'{target} 已生成过')
        if reason == "catch_up" and _has_daily_digest(store, target):
            return skipped(f'{target} 已有日报')
    finally:
        store.close()

    if not STATE.begin(cfg, [target], False, 'scheduled'):
        return skipped('已有任务正在运行')
    _run_job([target], True, True, False, bool(settings.notify))
    result = STATE.last_result or {}
    if result.get("ok"):
        store = Store(cfg.db_path)
        try:
            store.set_meta(_SCHEDULED_MARKER_KEY, marker)
        finally:
            store.close()
        return {"status": "ok", "error": ""}
    error = str(result.get("error") or "生成失败")
    _notify_scheduled_failure(cfg, settings, target, error)
    return {"status": "error", "error": error}


def _notify_scheduled_failure(cfg: Config, settings: Any, target: str, error: str) -> None:
    """定时任务失败时提醒一次（登录失效、模型不可用等）。

    同一目标日期在同一触发日只提醒一次，避免每半小时补跑都重复发送。
    """
    if not (cfg.webhook.configured and getattr(cfg.schedule, "notify", False)):
        return
    marker = f"{_now_local(cfg).date().isoformat()}:{getattr(settings, 'target', '')}"
    key = f"scheduled_fail_notice:{target}"
    store = Store(cfg.db_path)
    try:
        if store.get_meta(key) == marker:
            return
    finally:
        store.close()
    from ..notify.webhook import push_alert

    text = (f"日期：{target}\n原因：{error}\n\n"
            "可在面板「日志」里查看详情。若提示登录失效，请在设置里重新填写 B 站 Cookie（SESSDATA）后重新生成。")
    try:
        result = asyncio.run(push_alert(cfg.webhook, title="观己 · 定时日报失败", text=text))
    except Exception:
        result = None
    if result is not None and result.ok:
        store = Store(cfg.db_path)
        try:
            store.set_meta(key, marker)
        finally:
            store.close()
        STATE.note("已发送定时失败提醒", stage="推送")
    else:
        STATE.note("定时失败提醒未能发送，请检查 Webhook 配置", "WARN", "推送")

def _make_scheduler() -> Any:
    from ..scheduler import DailyScheduler

    return DailyScheduler(_load_cfg, _scheduled_runner, log=STATE.log)


SCHEDULER = _make_scheduler()


# --------------------------------------------------------------------- HTTP
_GATEWAY_SERVER_CLASS: type | None = None
if hasattr(socketserver, "UnixStreamServer") and hasattr(socket, "AF_UNIX"):
    class _GatewayHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = False
        gateway_mode = True

    _GATEWAY_SERVER_CLASS = _GatewayHTTPServer


class WebRequestHandler(BaseHTTPRequestHandler):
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
        query = urllib.parse.urlparse(self.path).query
        revalidate = name in ("ui.css", "ui.js") and not urllib.parse.parse_qs(query).get("v")
        if revalidate:
            self._send_asset(200, body, mime, revalidate=True)
        else:
            self._send_asset(200, body, mime, cache_seconds=PUBLIC_ASSET_CACHE_SEC)
        return True

    def _send_asset(self, code: int, body: bytes, content_type: str,
                    cache_seconds: int = 0, *, revalidate: bool = False) -> None:
        """静态资源响应：可给浏览器缓存（含网关模式下的静态资源/封面）并按需 gzip。"""
        tag = ""
        cache_header = "no-cache" if revalidate else (
            f"public, max-age={cache_seconds}" if cache_seconds > 0 else "no-store"
        )
        if cache_seconds > 0 or revalidate:
            # ETag 让 ui.css / ui.js 改了之后立刻生效，未改则走 304
            tag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if (self.headers.get("If-None-Match") or "").strip() == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache_header)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                return
        payload = body
        is_gzip = False
        if _should_gzip(self.headers, content_type, len(body)):
            key = tag or hashlib.sha256(body).hexdigest()[:32]
            payload = _gzip_bytes(key, body)
            is_gzip = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if is_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if tag:
            self.send_header("ETag", tag)
        self.send_header("Cache-Control", cache_header)
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(payload)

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


    def _json(self, data: Any, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, message: str, code: int = 400) -> None:
        self._json({"ok": False, "error": message}, code)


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


# 路由补丁类依赖本模块的配置与状态符号，只能等顶层定义完再导入
from .routes_auth import AuthRoutes  # noqa: E402
from .routes_backup import BackupRoutes  # noqa: E402
from .routes_digest import DigestRoutes  # noqa: E402
from .routes_settings import SettingsRoutes  # noqa: E402


class Handler(DigestRoutes, SettingsRoutes, BackupRoutes, AuthRoutes, WebRequestHandler):
    """对外实际使用的处理器：基类 + 各路由域补丁类。"""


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
    # Complete the local upgrade before exposing routes or running catch-up jobs.
    from ..storage.manager import MigrationError
    try:
        from ..providers.bilibili_audio import cleanup_stale
        startup = _load_cfg()
        with Store(startup.db_path):
            pass
        cleanup_stale(startup.data_dir / '.asr')
    except MigrationError as exc:
        raise SystemExit(f'观己无法打开本地数据库：{exc}') from exc
    if gateway_socket:
        # SIGTERM from the package supervisor should unwind socket ownership.
        def terminate(signum, frame):
            raise SystemExit(0)

        previous = signal.signal(signal.SIGTERM, terminate)
        SCHEDULER.start()
        try:
            _serve_gateway(gateway_socket)
        finally:
            SCHEDULER.stop()
            signal.signal(signal.SIGTERM, previous)
        return
    _SUPERVISED = True
    current = (host, port)
    last_good = (host, port)

    SCHEDULER.start()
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
    finally:
        SCHEDULER.stop()
