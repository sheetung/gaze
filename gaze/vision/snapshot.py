"""画面采样取帧：用 B 站官方「视频预览图」代替下载视频。

为什么用它
--------------
* 官方接口 ``x/player/videoshot`` 会为视频生成**全片预览帧**（实测 1822 秒的视频有
  365 帧、约每 5 秒一张、单帧 480×270，4 张 10×10 雪碧图）。覆盖完整、体积很小
  （每片 ~1 MB），不需要下载视频、不需要本地视频文件，也不占磁盘。
* 代价是「只能取到最近的预览帧」，做不到任意秒级精确抽帧；对判断画面类型、
  PPT/图表/广告口播已经够用。

裁定策略：给定时间点 → 在 ``index`` 里找最近的秒数 → 换算出雪碧图序号与格子坐标
→ 用 ffmpeg 裁出单帧。雪碧图缓存到 ``cache/snapshots``，同一视频不重复下载。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..config import BilibiliSettings
from ..transcript.pipeline import _run_command, require_bvid

SNAPSHOT_API = "https://api.bilibili.com/x/player/videoshot"
SNAPSHOT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# 这些 code 代表「拿不到预览图」，属于可预期情况，不该当成异常刷日志
NO_SNAPSHOT_CODES = {-404, 404, -10403, -400, -2}
RISK_CODES = {-352, -412, -403, 412}


class SnapshotError(RuntimeError):
    """预览图不可用（与「抽帧失败」区分：前者是数据源没有，后者是工具出错）。"""


@dataclass(frozen=True)
class SnapshotSheet:
    """一份视频预览图的结构：雪碧图地址、时间索引与格子布局。"""

    images: tuple[str, ...]
    seconds: tuple[int, ...]
    grid: tuple[int, int]
    tile: tuple[int, int]

    @property
    def per_sheet(self) -> int:
        return max(1, self.grid[0] * self.grid[1])

    def nearest_position(self, target: float) -> int:
        """返回索引数组里离 ``target`` 秒最近的位置（数组下标）。"""
        if not self.seconds:
            return -1
        best, best_gap = 0, None
        for pos, second in enumerate(self.seconds):
            gap = abs(second - target)
            if best_gap is None or gap < best_gap:
                best, best_gap = pos, gap
        return best

    def locate(self, position: int) -> tuple[int, int, int, int]:
        """位置 → (雪碧图序号, 列, 行, 该图第几格)。"""
        sheet = position // self.per_sheet
        within = position % self.per_sheet
        row, col = divmod(within, max(1, self.grid[0]))
        return sheet, col, row, within


def normalize_sprite_url(url: str) -> str:
    """接口返回的是协议相对地址（``//i0.hdslb.com/...``），补成 https。"""
    text = str(url or "").strip()
    if text.startswith("//"):
        return "https:" + text
    return text


class BilibiliSnapshotFetcher:
    """用官方预览图取帧（默认取帧方式）。"""

    def __init__(
        self,
        settings: BilibiliSettings,
        cache_dir: Path,
        *,
        ffmpeg: str = "",
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.cache_dir = Path(cache_dir)
        self.ffmpeg = ffmpeg or "ffmpeg"
        self.timeout = timeout or max(10.0, float(settings.timeout or 20.0))
        self._client = client
        self._own_client = client is None
        self._sheets: dict[str, SnapshotSheet | None] = {}
        self._closed = False
        self.last_error = ""
        self.frame_long_edge: int | None = None  # 与 ffmpeg 取帧器保持同一接口

    # ---------- 生命周期 ----------
    @property
    def ffmpeg_path(self) -> str | None:
        import shutil

        return shutil.which(self.ffmpeg or "ffmpeg")

    @property
    def available(self) -> bool:
        return bool(self.settings.sessdata) and bool(self.ffmpeg_path)

    def unavailable_reason(self) -> str | None:
        if not self.settings.sessdata:
            return "画面采样需要 B 站登录信息（设置里填 SESSDATA 后即可用官方预览图）"
        if not self.ffmpeg_path:
            return (f"裁切预览图需要 ffmpeg（查找的是 {self.ffmpeg or 'ffmpeg'}），"
                    "可在 config.toml 的 [vision] ffmpeg 指定完整路径")
        return None

    def close(self) -> None:
        self._sheets = {}
        self._closed = True
        client = self._client
        self._client = None
        if self._own_client and client is not None:
            try:
                asyncio.get_event_loop().run_until_complete(client.aclose())
            except Exception:
                pass

    def __del__(self):  # pragma: no cover - 解释器退出兜底
        try:
            self.close()
        except Exception:
            pass

    # ---------- 网络 ----------
    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": SNAPSHOT_UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
        }
        cookie = self.settings.cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True,
                                             headers=self._headers())
            self._own_client = True
        return self._client

    async def _sheet(self, bvid: str, page: int = 1) -> SnapshotSheet | None:
        cache_key = f"{bvid}:{page}"
        if cache_key in self._sheets:
            return self._sheets[cache_key]
        client = self._http()
        try:
            response = await client.get(SNAPSHOT_API, params={"bvid": bvid, "index": page})
            payload = response.json()
        except Exception as exc:
            self.last_error = f"预览图接口请求失败：{type(exc).__name__}"
            self._sheets[cache_key] = None
            return None
        code = payload.get("code")
        if code in RISK_CODES:
            self.last_error = f"B 站风控，暂时拿不到预览图（code {code}）"
            self._sheets[cache_key] = None
            return None
        data = payload.get("data") or {}
        images = [normalize_sprite_url(u) for u in (data.get("image") or []) if str(u).strip()]
        seconds: list[int] = []
        for raw in data.get("index") or []:
            try:
                seconds.append(int(float(raw)))
            except (TypeError, ValueError):
                continue
        tile = (int(data.get("img_x_size") or 0), int(data.get("img_y_size") or 0))
        grid = (int(data.get("img_x_len") or 0), int(data.get("img_y_len") or 0))
        if code in NO_SNAPSHOT_CODES or not images or not seconds or min(tile) <= 0 or min(grid) <= 0:
            self.last_error = ("这条视频没有官方预览图"
                               + (f"（code {code}）" if code not in (0, None) else ""))
            self._sheets[cache_key] = None
            return None
        sheet = SnapshotSheet(tuple(images), tuple(seconds), grid, tile)
        self._sheets[cache_key] = sheet
        return sheet

    async def _sprite(self, bvid: str, page: int, index: int, url: str) -> Path | None:
        """下载（或复用）一张雪碧图，返回本地路径。"""
        folder = self.cache_dir / "snapshots"
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
        target = folder / f"{bvid}-p{page}-s{index}-{digest}.jpg"
        if target.is_file() and target.stat().st_size > 0:
            return target
        client = self._http()
        for attempt in range(2):
            try:
                response = await client.get(url)
                if response.status_code == 200 and response.content:
                    target.write_bytes(response.content)
                    return target
            except Exception as exc:
                self.last_error = f"下载预览图失败：{type(exc).__name__}"
                if attempt == 0:
                    continue
        return None

    async def _crop(self, sprite: Path, tile: tuple[int, int], col: int, row: int,
                    out: Path) -> bool:
        width, height = tile
        x, y = col * width, row * height
        cmd = [
            self.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(sprite),
            "-vf", f"crop={width}:{height}:{x}:{y}",
            "-frames:v", "1", str(out),
        ]
        try:
            code, err = await _run_command(cmd, timeout=self.timeout,
                                           error_cls=RuntimeError, what="裁切预览图")
        except (RuntimeError, OSError) as exc:
            self.last_error = f"裁切预览图失败：{exc}"
            return False
        if out.is_file() and out.stat().st_size > 0:
            return True
        tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
        self.last_error = ("裁切预览图失败"
                           + (f"：{tail[-1][:160]}" if tail else f"（退出码 {code}）"))
        return False

    # ---------- 取帧接口 ----------
    async def fetch(self, bvid: str, timestamps: list[float], out_dir: Path,
                    *, page: int = 1) -> dict[float, Path]:
        require_bvid(bvid, error_cls=ValueError)
        if not self.available:
            return {}
        sheet = await self._sheet(bvid, page)
        if sheet is None:
            return {}
        out_dir.mkdir(parents=True, exist_ok=True)
        frames: dict[float, Path] = {}
        sprites: dict[int, Path | None] = {}
        for idx, ts in enumerate(timestamps):
            position = sheet.nearest_position(ts)
            if position < 0:
                continue
            sheet_no, col, row, _ = sheet.locate(position)
            if sheet_no not in sprites:
                sprites[sheet_no] = await self._sprite(bvid, page, sheet_no, sheet.images[sheet_no])
            sprite = sprites[sheet_no]
            if sprite is None:
                continue
            out = out_dir / f"{bvid}_{idx:02d}.jpg"
            if await self._crop(sprite, sheet.tile, col, row, out):
                frames[ts] = out
            if not self.available:  # pragma: no cover - 防御性
                break
        return frames

    def describe_environment(self) -> dict[str, Any]:
        from .env import describe_vision_environment
        from ..config import VisionSettings

        settings = VisionSettings(
            enabled=True, max_frames=1, min_interval_sec=1, scene_detect=False,
            frame_long_edge=720, frames_per_request=1,
            run_when_transcript_chars_below=0, run_when_subtitle_coverage_below=0.0,
            ffmpeg=self.ffmpeg,
        )
        return describe_vision_environment(settings, bilibili=self.settings)