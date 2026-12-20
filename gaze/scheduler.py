"""内置定时调度：只用标准库，随 ``gaze serve`` 生命周期运行。

设计要点
--------
* 时间计算（``compute_next_run``）是纯函数，便于单测；线程只负责等待与触发。
* 用 ``threading.Event`` 挂起/唤醒，而不是 ``time.sleep`` 轮询：
  ``reload()`` 能毫秒级生效，``stop()`` 能立刻退出。
* 是否真的跑、跑哪一天、要不要跳过，由上层注入的 ``runner`` 决定
  （那里才有数据库、并发锁和凭据检查）。
"""

from __future__ import annotations

import re
import threading
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SCHEDULE_TARGETS: tuple[str, ...] = ("yesterday", "today")
TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# 单次等待上限：即使系统时间被调整、或跨天，也能自愈
MAX_WAIT_SEC = 1800.0
# 未启用/没有下次时间时的休眠：仍要能被 reload() 立刻唤醒
IDLE_WAIT_SEC = 60.0
MIN_WAIT_SEC = 0.2


def normalize_days(days: Iterable[str] | None) -> list[str]:
    """把星期列表规范成 ``WEEKDAYS`` 顺序、去重、丢弃非法值。空列表表示每天。"""
    if not days:
        return []
    if isinstance(days, str):
        days = [days]
    wanted = {str(day).strip().lower() for day in days}
    return [day for day in WEEKDAYS if day in wanted]


def parse_time_of_day(value: str) -> tuple[int, int]:
    """解析 ``HH:MM``；非法值抛 ValueError（调用方决定回退还是报错）。"""
    match = TIME_PATTERN.match(str(value or "").strip())
    if not match:
        raise ValueError("触发时间格式应为 HH:MM（24 小时制）")
    return int(match.group(1)), int(match.group(2))


def compute_next_run(now: datetime, settings: Any, tz: ZoneInfo) -> datetime | None:
    """返回 ``now`` 之后最近一次触发时间；未启用或配置非法时返回 None。

    - 空 ``days`` 表示每天；否则只在这些星期触发。
    - 当天时间点已过（或正好等于）就顺延到下一个匹配日，跨月/跨年由
      ``timedelta`` 自然处理。
    """
    if not getattr(settings, "enabled", False):
        return None
    try:
        hour, minute = parse_time_of_day(getattr(settings, "time", ""))
    except ValueError:
        return None

    local = now if now.tzinfo is not None else now.replace(tzinfo=tz)
    local = local.astimezone(tz)
    days = set(normalize_days(getattr(settings, "days", None)))

    # 一周之内必然覆盖所有星期，8 天足够跨过所有边界
    for offset in range(0, 8):
        day: date = (local + timedelta(days=offset)).date()
        if days and WEEKDAYS[day.weekday()] not in days:
            continue
        candidate = datetime.combine(day, dtime(hour, minute), tzinfo=tz)
        if candidate > local:
            return candidate
    return None


def target_date_for(now: datetime, settings: Any, tz: ZoneInfo) -> str:
    """按 ``settings.target`` 算出本次要生成的日期（本地时区）。"""
    local = (now if now.tzinfo is not None else now.replace(tzinfo=tz)).astimezone(tz)
    day = local.date()
    if getattr(settings, "target", "yesterday") != "today":
        day = day - timedelta(days=1)
    return day.isoformat()


class DailyScheduler:
    """后台守护线程：到点调用一次 ``runner(settings, reason)``。

    ``config_loader()`` 返回当前 :class:`gaze.config.Config`；``runner`` 返回
    ``{"status": "ok"|"skipped"|"error", "error": "..."}``。
    """

    def __init__(
        self,
        config_loader: Callable[[], Any],
        runner: Callable[[Any, str], dict[str, Any]],
        log: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._load_config = config_loader
        self._runner = runner
        self._log = log or (lambda message: None)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._next_run: datetime | None = None
        self._last_run: datetime | None = None
        self._last_status = "idle"
        self._last_error = ""

    # -- 生命周期
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wakeup.clear()
            thread = threading.Thread(target=self._loop, name="gaze-scheduler", daemon=True)
            self._thread = thread
        thread.start()

    def reload(self) -> None:
        """配置变更后调用：唤醒线程立即重读配置并重算下次触发。"""
        self._wakeup.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wakeup.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def status(self) -> dict[str, Any]:
        settings = None
        try:
            settings = self._load_config().schedule
            enabled = bool(settings.enabled)
        except Exception:  # 配置读不到时不要把面板状态打挂
            enabled = False
        # 现算而不是只用缓存：保存设置后 status() 立刻反映新时间，
        # 不用等后台线程被唤醒重算（否则响应里的 next_run 会滞后一拍）。
        next_run = None
        if enabled and settings is not None:
            _, tz = self._settings_and_tz()
            if tz is not None:
                next_run = compute_next_run(self._clock(), settings, tz)
        with self._lock:
            self._next_run = next_run
            last_run = self._last_run
        # last_run 由 UTC 时钟产生；面板/前端按配置时区显示才符合直觉
        if last_run is not None:
            try:
                last_run = last_run.astimezone(ZoneInfo(self._load_config().timezone))
            except Exception:
                pass
        return {
            "enabled": enabled,
            "next_run": next_run.isoformat() if next_run else "",
            "last_run": last_run.isoformat() if last_run else "",
            "last_status": self._last_status,
            "last_error": self._last_error,
        }

    # -- 内部
    def _settings_and_tz(self) -> tuple[Any | None, ZoneInfo | None]:
        try:
            cfg = self._load_config()
        except Exception as exc:
            self._log(f"定时任务无法读取配置：{type(exc).__name__}")
            return None, None
        try:
            return cfg.schedule, ZoneInfo(cfg.timezone)
        except Exception:
            return cfg.schedule, ZoneInfo("UTC")

    def _run_once(self, settings: Any, reason: str) -> None:
        label = "补跑" if reason == "catch_up" else "定时"
        try:
            result = self._runner(settings, reason) or {}
            status = str(result.get("status") or "ok")
            error = str(result.get("error") or "")
        except Exception as exc:  # runner 出错不能把调度线程打死
            status, error = "error", f"{type(exc).__name__}: {exc}"
            self._log(f"定时任务失败：{error}")
        with self._lock:
            self._last_run = self._clock()
            self._last_status = status
            self._last_error = error
        self._log(f"{label}任务结束：{status}")

    def _loop(self) -> None:
        startup = True
        pending = None
        last_fired = None
        while not self._stop.is_set():
            settings, tz = self._settings_and_tz()
            now = self._clock()
            next_run = compute_next_run(now, settings, tz) if tz else None
            with self._lock:
                self._next_run = next_run

            wait = IDLE_WAIT_SEC
            if next_run is not None:
                local = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=tz)
                # next_run 已校验配置。只允许触发当地当天的计划，跨日唤醒不补发过期任务。
                today = datetime.combine(local.date(), next_run.time(), tzinfo=tz)
                days = normalize_days(settings.days)
                due = local >= today and (not days or WEEKDAYS[local.weekday()] in days)
                if due and today != last_fired:
                    # 30 分钟仅是检查间隔。只有之前等待的计划到点才触发，
                    # 配置重载不能把已过去的时间当作一次启动补跑。
                    scheduled = pending == today or (startup and local == today)
                    if scheduled or (startup and settings.catch_up):
                        last_fired = today
                        startup = False
                        pending = None
                        self._run_once(settings, 'schedule' if scheduled else 'catch_up')
                        continue
                wait = next_run.timestamp() - local.timestamp()
                wait = min(max(wait, MIN_WAIT_SEC), MAX_WAIT_SEC)

            startup = False
            pending = next_run
            if self._wakeup.wait(timeout=wait):
                self._wakeup.clear()
