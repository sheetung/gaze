"""配置加载：TOML 文件 + 环境变量覆盖。

设计要点
--------
* 只依赖标准库 ``tomllib``（Python 3.11+）。3.10 若装了 ``tomli`` 则用它。
* 敏感值优先从环境变量取，避免 Cookie / API Key 落进仓库。
* 所有可选段落都给出安全默认值，缺字段不会崩。
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - 3.10 兼容
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover
        _toml = None  # type: ignore[assignment]


DEFAULT_CONFIG: dict[str, Any] = {
    "general": {
        "timezone": "Asia/Shanghai",
        "data_dir": "./data",
    },
    "bilibili": {
        "sessdata": "",
        "bili_jct": "",
        "buvid3": "",
        "request_interval": 1.2,
        "request_jitter": 0.6,
        "max_concurrency": 2,
        "max_retries": 4,
        "timeout": 20.0,
        "risk_policy": "backoff",
    },
    "llm": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "api_key_env": "GAZE_LLM_API_KEY",
        "item_model": "deepseek-chat",
        "digest_model": "deepseek-chat",
        "vision_model": "",
        "temperature": 0.3,
        "max_tokens": 4096,
        "request_timeout": 180.0,
        "chunk_chars": 8000,
        "chunk_overlap": 400,
        "summary_target_chars": 1200,
        # 单日 token 预算上限；0 表示不限制。超过后新的请求会被拒绝。
        "max_daily_tokens": 0,
    },
    "transcript": {
        "prefer": ["cc", "ai", "asr"],
        "asr": {
            "backend": "local",
            "local": {
                "model": "small",
                "device": "auto",
                "compute_type": "int8",
                "max_duration_sec": 5400,
            },
            "cloud": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "",
                "api_key_env": "OPENAI_API_KEY",
                "model": "whisper-1",
                "chunk_sec": 600,
            },
        },
    },
    "vision": {
        "enabled": True,
        # 画面采样需要本地视频文件：目录（{bvid}.mp4）或取视频命令（{bvid}/{out}）
        "video_dir": "",
        "video_cmd": "",
        # ffmpeg 可执行文件；留空按 PATH 查找
        "ffmpeg": "",
        # 关键帧预算：整片总共抽多少张
        "sampling_profile": "balanced",
        "deduplicate": True,
        "crop_black_bars": True,
        # 仅按间隔采样时使用，智能模式由官方预览图的变化决定。
        "min_interval_sec": 15,
        "scene_detect": True,
        "frame_long_edge": 720,
        "frames_per_request": 4,
        "run_when_transcript_chars_below": 1500,
        "run_when_subtitle_coverage_below": 0.45,
    },
    "digest": {
        "window": "yesterday",
        "max_videos_per_day": 60,
        "skip_under_sec": 15,
        "skip_watched_under_sec": 0,
        "trend_days": 14,
        "include_trend": False,
        "merge_repeats": True,
    },
    "render": {
        "formats": ["markdown", "html"],
        "inline_thumbnails": True,
        "filename": "{date}-bilibili-daily",
        "retention_days": 30,
    },
    "privacy": {
        "mask_creators": False,
    },
    # 网页面板：allow_lan=True 时监听 0.0.0.0（同网段可访问，需重启生效）
    "web": {
        "allow_lan": False,
        "port": 8787,
    },
    # 定时自动生成：随 gaze serve 在后台跑，仅标准库实现
    "schedule": {
        "enabled": False,          # 默认关闭，用户在面板里主动开启
        "time": "08:00",           # 24 小时制 HH:MM
        "days": [],                # 空 = 每天；否则 mon..sun 子集
        "target": "yesterday",     # yesterday / today
        "notify": True,            # 跑完后按 Webhook 配置推送
        "catch_up": True,          # 启动时错过时间点且目标日无日报则补跑
    },
    # 日报生成后推送到 Webhook
    "webhook": {
        "enabled": False,
        "url": "",
        "format": "generic",   # generic / wecom / dingtalk / feishu / slack
        "secret": "",          # 钉钉、飞书机器人加签密钥（可选）
        "mode": "summary",     # summary（摘要）/ full（含单条）
        "timeout": 15.0,
        # 卡片里「查看完整日报」按钮指向的地址（留空则不显示按钮）
        "report_url": "",
    },
}

# 环境变量 → 配置路径。环境变量永远覆盖文件。
_ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "BILI_SESSDATA": ("bilibili", "sessdata"),
    "BILI_JCT": ("bilibili", "bili_jct"),
    "BILI_BUVID3": ("bilibili", "buvid3"),
    "GAZE_LLM_API_KEY": ("llm", "api_key"),
    "GAZE_LLM_BASE_URL": ("llm", "base_url"),
    "GAZE_ITEM_MODEL": ("llm", "item_model"),
    "GAZE_DIGEST_MODEL": ("llm", "digest_model"),
    "GAZE_VISION_MODEL": ("llm", "vision_model"),
    "GAZE_DATA_DIR": ("general", "data_dir"),
    "GAZE_TIMEZONE": ("general", "timezone"),
    "GAZE_ALLOW_LAN": ("web", "allow_lan"),
    "GAZE_PORT": ("web", "port"),
    "GAZE_VIDEO_DIR": ("vision", "video_dir"),
    "GAZE_VIDEO_CMD": ("vision", "video_cmd"),
    "GAZE_FFMPEG": ("vision", "ffmpeg"),
    "GAZE_WEBHOOK_URL": ("webhook", "url"),
    "GAZE_WEBHOOK_FORMAT": ("webhook", "format"),
    "GAZE_WEBHOOK_SECRET": ("webhook", "secret"),
    "GAZE_WEBHOOK_REPORT_URL": ("webhook", "report_url"),
}


class ConfigError(RuntimeError):
    """配置非法或缺失关键项。"""


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _lookup_env(spec: str) -> str:
    """``GAZE_LLM_API_KEY`` 这种写法表示“从该环境变量读值”。"""
    return os.environ.get(spec, "")


@dataclass
class LLMSettings:
    base_url: str
    api_key: str = field(repr=False)
    item_model: str
    digest_model: str
    vision_model: str
    temperature: float
    max_tokens: int
    request_timeout: float
    chunk_chars: int
    chunk_overlap: int
    summary_target_chars: int
    max_daily_tokens: int = 0

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)


@dataclass
class BilibiliSettings:
    sessdata: str = field(repr=False)
    bili_jct: str = field(repr=False)
    buvid3: str = field(repr=False)
    request_interval: float
    request_jitter: float
    max_concurrency: int
    max_retries: int
    timeout: float
    risk_policy: str
    account_uid: str = field(default='', repr=False)

    @property
    def has_login(self) -> bool:
        return bool(self.sessdata)

    def cookie_header(self) -> str:
        parts = []
        if self.sessdata:
            parts.append(f"SESSDATA={self.sessdata}")
        if self.bili_jct:
            parts.append(f"bili_jct={self.bili_jct}")
        if self.buvid3:
            parts.append(f"buvid3={self.buvid3}")
        return "; ".join(parts)


@dataclass
class ASRSettings:
    backend: str
    local_model: str
    device: str
    compute_type: str
    max_duration_sec: int
    cloud_base_url: str
    cloud_api_key: str = field(repr=False)
    cloud_key_env: str
    cloud_model: str
    cloud_chunk_sec: int

    @property
    def cloud_key(self) -> str:
        return self.cloud_api_key or _lookup_env(self.cloud_key_env)


@dataclass
class VisionSettings:
    enabled: bool
    max_frames: int
    min_interval_sec: int
    scene_detect: bool
    frame_long_edge: int
    frames_per_request: int
    run_when_transcript_chars_below: int
    run_when_subtitle_coverage_below: float
    # 抽帧依赖本地视频来源与 ffmpeg；三者缺一即整条视觉通道跳过
    video_dir: str = ""
    video_cmd: str = ""
    ffmpeg: str = ""
    deduplicate: bool = True
    crop_black_bars: bool = True
    sampling_profile: str = 'balanced'


@dataclass
class DigestSettings:
    window: str
    max_videos_per_day: int
    skip_under_sec: int
    trend_days: int
    include_trend: bool
    merge_repeats: bool
    skip_watched_under_sec: int = 0


@dataclass
class WebhookSettings:
    enabled: bool
    url: str = field(repr=False)
    format: str
    secret: str
    mode: str
    timeout: float
    report_url: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.url)


@dataclass
class RenderSettings:
    formats: list[str]
    inline_thumbnails: bool
    filename: str
    retention_days: int = 30


@dataclass
class ScheduleSettings:
    enabled: bool = False
    time: str = "08:00"
    days: list[str] = field(default_factory=list)
    target: str = "yesterday"
    notify: bool = True
    catch_up: bool = True


@dataclass
class Config:
    data_dir: Path
    timezone: str
    bilibili: BilibiliSettings
    llm: LLMSettings
    prefer_sources: list[str]
    asr: ASRSettings
    vision: VisionSettings
    digest: DigestSettings
    render: RenderSettings
    mask_creators: bool
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    allow_lan: bool = False
    web_port: int = 8787
    webhook: WebhookSettings = None  # type: ignore[assignment]
    raw: dict[str, Any] = field(default_factory=dict)

    # 目录
    @property
    def db_path(self) -> Path:
        return self.data_dir / "digest.sqlite3"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.cache_dir, self.export_dir):
            path.mkdir(parents=True, exist_ok=True)

    def require_llm(self) -> None:
        if not self.llm.has_key:
            raise ConfigError(
                "未配置 LLM API Key：请设置环境变量 "
                f"{DEFAULT_CONFIG['llm']['api_key_env']}，或在 config.toml 的 [llm] 段填写 api_key。"
            )


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def load_config(path: str | Path | None = None, *, overrides: Mapping[str, Any] | None = None) -> Config:
    """加载配置。

    参数
    ----
    path
        TOML 文件路径；为 ``None`` 时尝试 ``./config.toml``，不存在则仅用默认值 + 环境变量。
    overrides
        调用方直接覆盖的字典（测试/CLI 参数用），优先级最高。
    """
    data = copy.deepcopy(DEFAULT_CONFIG)

    resolved: Path | None = None
    if path is not None:
        resolved = Path(path)
        if not resolved.exists():
            raise ConfigError(f"配置文件不存在：{resolved}")
    else:
        # 与网页面板保持同一优先级：GAZE_CONFIG_PATH > ./config.toml > 默认值。
        # 否则容器里会出现「面板保存了、CLI 读不到」的割裂。
        env_path = os.environ.get("GAZE_CONFIG_PATH")
        if env_path:
            candidate = Path(env_path).expanduser()
            if candidate.is_file():
                resolved = candidate
        if resolved is None and Path("config.toml").is_file():
            resolved = Path("config.toml")

    if resolved is not None:
        if _toml is None:  # pragma: no cover
            raise ConfigError("当前 Python 缺少 tomllib/tomli，无法读取 TOML 配置")
        with resolved.open("rb") as fh:
            loaded = _toml.load(fh)
        data = _deep_merge(data, loaded)
        # 相对 data_dir 以配置文件所在目录为基准
        base = resolved.parent
    else:
        base = Path.cwd()

    for env_name, dotted in _ENV_OVERRIDES.items():
        value = os.environ.get(env_name)
        if value:
            node = data
            for key in dotted[:-1]:
                node = node.setdefault(key, {})
            node[dotted[-1]] = value

    if overrides:
        data = _deep_merge(data, overrides)

    general = data["general"]
    data_dir = Path(str(general.get("data_dir") or "./data")).expanduser()
    if not data_dir.is_absolute():
        data_dir = (base / data_dir).resolve()

    llm_raw = data["llm"]
    api_key = str(llm_raw.get("api_key") or "")
    if not api_key:
        env_spec = str(llm_raw.get("api_key_env") or "GAZE_LLM_API_KEY")
        api_key = _lookup_env(env_spec)

    llm = LLMSettings(
        base_url=str(llm_raw.get("base_url") or DEFAULT_CONFIG["llm"]["base_url"]).rstrip("/"),
        api_key=api_key,
        item_model=str(llm_raw.get("item_model") or "deepseek-chat"),
        digest_model=str(llm_raw.get("digest_model") or llm_raw.get("item_model") or "deepseek-chat"),
        vision_model=str(llm_raw.get("vision_model") or ""),
        temperature=_as_float(llm_raw.get("temperature"), 0.3),
        max_tokens=_as_int(llm_raw.get("max_tokens"), 4096),
        request_timeout=_as_float(llm_raw.get("request_timeout"), 180.0),
        chunk_chars=max(800, _as_int(llm_raw.get("chunk_chars"), 8000)),
        chunk_overlap=max(0, _as_int(llm_raw.get("chunk_overlap"), 400)),
        summary_target_chars=max(200, _as_int(llm_raw.get("summary_target_chars"), 1200)),
        max_daily_tokens=max(0, _as_int(llm_raw.get("max_daily_tokens"), 0)),
    )

    b_raw = data["bilibili"]
    bi = BilibiliSettings(
        sessdata=str(b_raw.get("sessdata") or ""),
        bili_jct=str(b_raw.get("bili_jct") or ""),
        buvid3=str(b_raw.get("buvid3") or ""),
        request_interval=max(0.0, _as_float(b_raw.get("request_interval"), 1.2)),
        request_jitter=max(0.0, _as_float(b_raw.get("request_jitter"), 0.6)),
        max_concurrency=max(1, _as_int(b_raw.get("max_concurrency"), 2)),
        max_retries=max(1, _as_int(b_raw.get("max_retries"), 4)),
        timeout=_as_float(b_raw.get("timeout"), 20.0),
        risk_policy=str(b_raw.get("risk_policy") or "backoff"),
        account_uid=str(b_raw.get('account_uid', '')),
    )

    t_raw = data["transcript"]
    asr_raw = t_raw.get("asr", {}) or {}
    asr_local = asr_raw.get("local", {}) or {}
    asr_cloud = asr_raw.get("cloud", {}) or {}
    asr = ASRSettings(
        backend=str(asr_raw.get("backend") or "local"),
        local_model=str(asr_local.get("model") or "small"),
        device=str(asr_local.get("device") or "auto"),
        compute_type=str(asr_local.get("compute_type") or "int8"),
        max_duration_sec=_as_int(asr_local.get("max_duration_sec"), 5400),
        cloud_base_url=str(asr_cloud.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
        cloud_api_key=str(asr_cloud.get("api_key") or ""),
        cloud_key_env=str(asr_cloud.get("api_key_env") or "OPENAI_API_KEY"),
        cloud_model=str(asr_cloud.get("model") or "whisper-1"),
        cloud_chunk_sec=max(30, _as_int(asr_cloud.get("chunk_sec"), 600)),
    )

    v_raw = data["vision"]
    profile = str(v_raw.get('sampling_profile') or 'balanced')
    defaults = {'economy': 32, 'balanced': 80, 'detailed': 120, 'custom': 12}
    if profile not in defaults:
        profile = 'balanced'
    limit = defaults[profile]
    if not _as_bool(v_raw.get('scene_detect'), True) or v_raw.get('video_dir') or v_raw.get('video_cmd'):
        limit = 12  # 旧间隔与本地视频没有动态限额
    vision = VisionSettings(
        enabled=_as_bool(v_raw.get("enabled"), True),
        sampling_profile=profile,
        max_frames=max(1, min(2000, _as_int(v_raw.get("max_frames"), limit))),
        deduplicate=_as_bool(v_raw.get("deduplicate"), True),
        crop_black_bars=_as_bool(v_raw.get("crop_black_bars"), True),
        min_interval_sec=max(1, _as_int(v_raw.get("min_interval_sec"), 15)),
        scene_detect=_as_bool(v_raw.get("scene_detect"), True),
        frame_long_edge=max(256, _as_int(v_raw.get("frame_long_edge"), 720)),
        frames_per_request=max(1, min(128, _as_int(v_raw.get("frames_per_request"), 4))),
        run_when_transcript_chars_below=_as_int(v_raw.get("run_when_transcript_chars_below"), 1500),
        run_when_subtitle_coverage_below=_as_float(v_raw.get("run_when_subtitle_coverage_below"), 0.45),
        video_dir=str(v_raw.get("video_dir") or "").strip(),
        video_cmd=str(v_raw.get("video_cmd") or "").strip(),
        ffmpeg=str(v_raw.get("ffmpeg") or "").strip(),
    )

    d_raw = data["digest"]
    digest = DigestSettings(
        window=str(d_raw.get("window") or "yesterday"),
        max_videos_per_day=max(1, _as_int(d_raw.get("max_videos_per_day"), 60)),
        skip_under_sec=max(0, _as_int(d_raw.get("skip_under_sec"), 15)),
        skip_watched_under_sec=max(0, _as_int(d_raw.get("skip_watched_under_sec"), 0)),
        trend_days=max(0, _as_int(d_raw.get("trend_days"), 14)),
        include_trend=_as_bool(d_raw.get("include_trend"), False),
        merge_repeats=_as_bool(d_raw.get("merge_repeats"), True),
    )

    r_raw = data["render"]
    retention = r_raw.get('retention_days', 30)
    if type(retention) is not int or not 0 <= retention <= 36500:
        retention = 0  # Never delete files on the basis of malformed input.
    formats = r_raw.get("formats") or ["markdown", "html"]
    if isinstance(formats, str):
        formats = [formats]
    render = RenderSettings(
        formats=[str(f).lower() for f in formats],
        inline_thumbnails=_as_bool(r_raw.get("inline_thumbnails"), True),
        filename=str(r_raw.get("filename") or "{date}-bilibili-daily"),
        retention_days=retention,
    )

    prefer = t_raw.get("prefer") or ["cc", "ai", "asr"]
    if isinstance(prefer, str):
        prefer = [prefer]

    web_raw = data.get("web") or {}
    hook_raw = data.get("webhook") or {}

    from .scheduler import normalize_days, parse_time_of_day

    s_raw = data.get("schedule") or {}
    sched_time = str(s_raw.get("time") or "08:00").strip()
    try:
        parse_time_of_day(sched_time)
    except ValueError:
        sched_time = "08:00"       # 手写配置写错时回退，保证面板仍能启动
    sched_target = str(s_raw.get("target") or "yesterday").strip().lower()
    if sched_target not in ("yesterday", "today"):
        sched_target = "yesterday"
    schedule = ScheduleSettings(
        enabled=_as_bool(s_raw.get("enabled"), False),
        time=sched_time,
        days=normalize_days(s_raw.get("days")),
        target=sched_target,
        notify=_as_bool(s_raw.get("notify"), True),
        catch_up=_as_bool(s_raw.get("catch_up"), True),
    )

    return Config(
        data_dir=data_dir,
        allow_lan=_as_bool(web_raw.get("allow_lan"), False),
        web_port=_as_int(web_raw.get("port"), 8787),
        webhook=WebhookSettings(
            enabled=_as_bool(hook_raw.get("enabled"), False),
            url=str(hook_raw.get("url") or ""),
            format=str(hook_raw.get("format") or "generic").lower(),
            secret=str(hook_raw.get("secret") or ""),
            mode=str(hook_raw.get("mode") or "summary").lower(),
            timeout=_as_float(hook_raw.get("timeout"), 15.0),
            report_url=str(hook_raw.get("report_url") or ""),
        ),
        timezone=str(general.get("timezone") or "Asia/Shanghai"),
        bilibili=bi,
        llm=llm,
        prefer_sources=[str(s) for s in prefer],
        asr=asr,
        vision=vision,
        digest=digest,
        render=render,
        mask_creators=_as_bool((data.get("privacy") or {}).get("mask_creators"), False),
        schedule=schedule,
        raw=data,
    )
