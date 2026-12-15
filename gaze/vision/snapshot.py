"""画面采样取帧：用 B 站官方「视频预览图」代替下载视频。

为什么用它
--------------
* 官方接口 ``x/player/videoshot`` 会为视频生成**全片预览帧**（实测 1822 秒的视频有
  365 帧、约每 5 秒一张、单帧 480×270，4 张 10×10 雪碧图）。覆盖完整、体积很小
  （每片 ~1 MB），不需要下载视频、不需要本地视频文件，也不占磁盘。
* 代价是「只能取到最近的预览帧」，做不到任意秒级精确抽帧；对判断画面类型、
  PPT/图表/广告口播已经够用。

裁定策略：给定时间点 → 在 ``index`` 里找最近的秒数 → 换算出雪碧图序号与格子坐标
→ 用 Pillow 裁出单帧（纯 Python 依赖，不调用 ffmpeg）。雪碧图缓存到
``cache/snapshots``，同一视频不重复下载。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..config import BilibiliSettings, VisionSettings
from ..progress import safe_error, visual_log
from ..transcript.pipeline import require_bvid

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
            if second < 0:
                continue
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
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.cache_dir = Path(cache_dir)
        self.timeout = timeout or max(10.0, float(settings.timeout or 20.0))
        self._client = client
        self._own_client = client is None
        self._sheets: dict[str, SnapshotSheet | None] = {}
        self._closed = False
        self.last_error = ""
        self.frame_long_edge: int | None = None  # 与 ffmpeg 取帧器保持同一接口

    # ---------- 生命周期 ----------
    @staticmethod
    def _pillow() -> Any:
        try:
            from PIL import Image  # noqa: F401

            return Image
        except Exception:
            return None

    @property
    def available(self) -> bool:
        return bool(self.settings.sessdata) and self._pillow() is not None

    def unavailable_reason(self) -> str | None:
        if not self.settings.sessdata:
            return "画面采样需要 B 站登录信息（设置里填 SESSDATA 后即可用官方预览图）"
        if self._pillow() is None:
            return "缺少图像处理组件 Pillow，无法裁切预览图（安装或更新到完整版即可）"
        return None

    def close(self) -> None:
        self._sheets = {}
        self._closed = True
        client = self._client
        self._client = None
        if self._own_client and client is not None and not client.is_closed:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    loop.create_task(client.aclose())
                elif not loop.is_closed():
                    loop.run_until_complete(client.aclose())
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
            visual_log(f'预览图接口请求失败（{safe_error(exc)}）', 'WARN')
            self._sheets[cache_key] = None
            return None
        code = payload.get("code")
        if code in RISK_CODES:
            self.last_error = f"B 站风控，暂时拿不到预览图（code {code}）"
            visual_log('B 站风控，预览图不可用', 'WARN')
            self._sheets[cache_key] = None
            return None
        data = payload.get("data") or {}
        images = [normalize_sprite_url(u) for u in (data.get("image") or []) if str(u).strip()]
        seconds: list[int] = []
        for raw in data.get("index") or []:
            try:
                seconds.append(int(float(raw)))
            except (TypeError, ValueError, OverflowError):
                seconds.append(-1)  # 保留雪碧图格子位置
        tile = (int(data.get("img_x_size") or 0), int(data.get("img_y_size") or 0))
        grid = (int(data.get("img_x_len") or 0), int(data.get("img_y_len") or 0))
        if code in NO_SNAPSHOT_CODES or not images or not any(s >= 0 for s in seconds) or min(tile) <= 0 or min(grid) <= 0:
            visual_log('官方预览图不可用，未取得有效画面索引', 'WARN')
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
                reason = f'HTTP {response.status_code}' if response.status_code != 200 else '空响应'
            except Exception as exc:
                self.last_error = f"下载预览图失败：{type(exc).__name__}"
                reason = safe_error(exc)
        visual_log(f'下载预览图失败（{reason}）', 'WARN')
        return None

    async def sample_previews(self, bvid: str, settings: VisionSettings, out_dir: Path,
                              *, page: int = 1, duration: int = 0, has_text: bool = False,
                              coverage: float = 0) -> dict[float, Path]:
        """先比较缩略图，再按官方秒数输出选中的原始格子。"""
        require_bvid(bvid, error_cls=ValueError)
        if not self.available:
            return {}
        from .selection import candidate_groups, frame_budget, save_selected, scan, select

        sheet = await self._sheet(bvid, page)
        if not sheet:
            return {}
        duration = duration if duration > 0 else max(sheet.seconds)
        budget, reason = frame_budget(settings, duration, has_text, coverage)
        groups = candidate_groups(sheet, budget, 0 if settings.scene_detect else settings.min_interval_sec)
        visual_log(f'{reason}，本片最多选 {budget} 帧，准备读取 {len(groups)} 张预览拼图')
        sprites = {}
        candidates = []
        for key, positions in groups.items():
            sprite = await self._sprite(bvid, page, key, sheet.images[key])
            if sprite is None:
                continue
            try:
                candidates.extend(await asyncio.to_thread(scan, sprite, sheet, positions, settings.crop_black_bars))
                sprites[key] = sprite
            except (OSError, ValueError) as exc:
                visual_log(f'预览图读取失败（{safe_error(exc)}）', 'WARN')
        chosen, removed = await asyncio.to_thread(select, candidates, budget, settings.scene_detect,
                                                  settings.deduplicate, duration)
        out_dir.mkdir(parents=True, exist_ok=True)
        frames = {}
        by_sprite = {}
        cropped = 0
        for frame in chosen:
            by_sprite.setdefault(frame.position // sheet.per_sheet, []).append(frame)
            x, y, right, bottom = frame.box
            cropped += (right - x, bottom - y) != sheet.tile
        for key, group in by_sprite.items():
            try:
                frames.update(await asyncio.to_thread(save_selected, sprites[key], group, out_dir))
            except (OSError, ValueError) as exc:
                visual_log(f'预览图裁切失败（{safe_error(exc)}）', 'WARN')
        mode = '智能采样' if settings.scene_detect else '间隔采样'
        missing = sum(map(len, groups.values())) - len(candidates) + len(chosen) - len(frames)
        batches = (len(frames) + settings.frames_per_request - 1) // settings.frames_per_request
        visual_log(f'官方预览图共 {len(sheet.seconds)} 个时间点，{mode}检查 {len(candidates)} 帧，'
                   f'去除相似 {removed} 帧，选取 {len(frames)} 帧，裁黑边 {cropped} 帧，读取失败 {missing} 帧，预计 {batches} 批',
                   'WARN' if missing else 'INFO')
        return frames

    async def _crop(self, sprite: Path, tile: tuple[int, int], col: int, row: int,
                    out: Path) -> bool:
        """从雪碧图裁出一格并写盘；纯 Pillow 实现，不需要 ffmpeg。"""
        Image = self._pillow()
        if Image is None:
            self.last_error = "缺少 Pillow，无法裁切预览图"
            return False
        width, height = tile
        x, y = col * width, row * height
        try:
            with Image.open(sprite) as sheet:
                frame = sheet.crop((x, y, x + width, y + height))
                if frame.mode not in ("RGB", "L"):
                    frame = frame.convert("RGB")
                frame.save(out, format="JPEG", quality=85)
        except Exception as exc:
            self.last_error = f"裁切预览图失败：{type(exc).__name__}"
            return False
        return out.is_file() and out.stat().st_size > 0

    # ---------- 取帧接口 ----------
    async def fetch(self, bvid: str, timestamps: list[float], out_dir: Path,
                    *, page: int = 1) -> dict[float, Path]:
        require_bvid(bvid, error_cls=ValueError)
        if not self.available:
            return {}
        sheet = await self._sheet(bvid, page)
        if sheet is None:
            return {}
        visual_log(f'官方预览图共 {len(sheet.seconds)} 个时间点，选取 {len(timestamps)} 帧')
        crop_errors = 0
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
            else:
                crop_errors += 1
            if not self.available:  # pragma: no cover - 防御性
                break
        if crop_errors:
            visual_log(f'预览图裁切失败 {crop_errors} 帧', 'WARN')
        return frames

    def describe_environment(self) -> dict[str, Any]:
        from .env import describe_vision_environment
        from ..config import VisionSettings

        settings = VisionSettings(
            enabled=True, max_frames=1, min_interval_sec=1, scene_detect=False,
            frame_long_edge=720, frames_per_request=1,
            run_when_transcript_chars_below=0, run_when_subtitle_coverage_below=0.0,
        )
        return describe_vision_environment(settings, bilibili=self.settings)
