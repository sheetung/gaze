"""在官方预览图的真实时间轴上选帧。只在有 Pillow 的预览图路径加载。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import ceil, isqrt
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageChops

if TYPE_CHECKING:
    from .snapshot import SnapshotSheet
    from ..config import VisionSettings


# 分钟上界（含），字幕充分、稀疏、缺失。实际用量还受可用帧与画面变化限制。
_BUDGETS = (
    (1, (4, 6, 8)), (3, (4, 8, 12)), (5, (6, 12, 16)),
    (10, (8, 16, 20)), (20, (8, 20, 28)), (30, (12, 24, 36)),
    (60, (16, 32, 48)), (120, (20, 40, 64)), (float('inf'), (24, 48, 80)),
)


def frame_budget(settings: VisionSettings, duration: int, has_text: bool, coverage: float) -> tuple[int, str]:
    cap = max(1, settings.max_frames)
    if not settings.scene_detect:
        return cap, '按间隔'
    profile = settings.sampling_profile
    if profile == 'custom':
        return cap, '自定义'
    tier = 2 if not has_text else (0 if coverage >= .8 else 1)
    base = next(row[tier] for minutes, row in _BUDGETS if duration <= minutes * 60)
    name, factor = {'economy': ('节省', .5), 'balanced': ('均衡', 1), 'detailed': ('详细', 1.5)}[profile]
    return min(cap, int(base * factor)), name + ' · ' + ('字幕充分', '字幕稀疏', '无字幕')[tier]


@dataclass
class Candidate:
    second: int
    position: int
    box: tuple[int, int, int, int]
    thumb: Image.Image
    change: float = 0


def spread(values: list, limit: int) -> list:
    """在有序列表中均匀取样，单帧取中间，多帧保留首尾。"""
    if len(values) <= limit:
        return values
    if limit == 1:
        return [values[len(values) // 2]]
    return [values[round(i * (len(values) - 1) / (limit - 1))] for i in range(limit)]


def candidate_groups(sheet: SnapshotSheet, budget: int, interval: int) -> dict[int, list[int]]:
    # 保留原始格子下标，过滤无效/重复时间后不能重新编号。
    positions = []
    last = -max(1, interval)
    for pos, second in enumerate(sheet.seconds):
        if pos >= sheet.per_sheet * len(sheet.images):
            break
        if second >= 0 and second - last >= max(1, interval):
            positions.append(pos)
            last = second
    groups = defaultdict(list)
    # 典型两小时视频约 1440 格，先在本地比较，选图额度不限制切换点的发现。
    for pos in spread(positions, max(1800, budget * 10)):
        groups[pos // sheet.per_sheet].append(pos)
    # 超长视频限制网络开销，始终覆盖片尾。
    return {key: groups[key] for key in spread(list(groups), max(24, budget))}


def content_box(frame: Image.Image) -> tuple[int, int, int, int]:
    """仅裁近似对称、连续的黑边。暗场、单侧阴影或剩余区域过小时保留。"""
    width, height = frame.size
    gray = frame.convert('L')
    bounds = gray.point([0] * 21 + [255] * 235).getbbox()
    if not bounds or gray.getextrema()[1] < 64:
        return (0, 0, width, height)
    left, top, right, bottom = bounds

    def margin(a: int, b: int, length: int) -> int:
        if min(a, b) < max(3, length * .025) or abs(a - b) > max(3, length * .035):
            return 0
        return min(a, b) if max(a, b) <= length * .4 else 0

    x = margin(left, width - right, width)
    y = margin(top, height - bottom, height)
    return x, y, width - x, height - y


def scan(sprite: Path, sheet: SnapshotSheet, positions: list[int], crop: bool) -> list[Candidate]:
    result = []
    w, h = sheet.tile
    with Image.open(sprite) as image:
        for pos in positions:
            _, col, row, _ = sheet.locate(pos)
            x, y = col * w, row * h
            if x + w > image.width or y + h > image.height:
                continue
            tile = image.crop((x, y, x + w, y + h)).convert('RGB')
            box = content_box(tile) if crop else (0, 0, w, h)
            thumb = tile.resize((32, 18), Image.Resampling.BOX, box=box)
            result.append(Candidate(sheet.seconds[pos], pos, (x+box[0], y+box[1], x+box[2], y+box[3]), thumb))
    return result


def difference(a: Candidate, b: Candidate) -> float:
    diff = ImageChops.difference(a.thumb, b.thumb).convert('L')
    # 平均色差之外也看局部变化，避免抹掉幻灯片中新增的小块内容。
    local = diff.resize((8, 6), Image.Resampling.BOX).getextrema()[1]
    return max(diff.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0)), local / 5)


def select(frames: list[Candidate], budget: int, smart: bool, deduplicate: bool,
           duration: int = 0) -> tuple[list[Candidate], int]:
    if not frames:
        return [], 0
    # 每约十分钟一段。预算不足时合并相邻时段，保证每段至少有一个名额。
    span = max(1, duration, frames[-1].second)
    count = min(budget, ceil(span / 600)) if smart else 1
    groups = defaultdict(list)
    for f in frames:
        groups[min(count - 1, f.second * count // span)].append(f)

    sections = []
    removed = 0
    for group in groups.values():
        kept = _filter(group, deduplicate)
        removed += len(group) - len(kept)
        if not smart:
            return spread(kept, budget), removed
        changes = sum(f.change >= 28 for f in kept)
        capacity = min(len(kept), 3 + isqrt(2 * changes)) if deduplicate else len(kept)
        sections.append((kept, capacity))

    # 每段先取一帧，再按各段的有效画面数量分配剩余额度。静止片段不用补满。
    quotas = [1] * len(sections)
    for _ in range(budget - len(sections)):
        available = (i for i, (_, cap) in enumerate(sections) if quotas[i] < cap)
        best = max(available, key=lambda i: sections[i][1] / (1 + quotas[i]), default=None)
        if best is None:
            break
        quotas[best] += 1
    return [f for (group, _), limit in zip(sections, quotas) for f in _representatives(group, limit)], removed


def _filter(frames: list[Candidate], deduplicate: bool) -> list[Candidate]:
    kept: list[Candidate] = []
    seen = set()
    previous = None
    for frame in frames:
        frame.change = difference(frame, previous) if previous else 0
        previous = frame
        if deduplicate:
            key = frame.thumb.tobytes()
            if key in seen or any(difference(frame, old) < 10 for old in reversed(kept[-24:])):
                continue
            seen.add(key)
        kept.append(frame)
    return kept


def _representatives(kept: list[Candidate], limit: int) -> list[Candidate]:
    if len(kept) <= limit:
        return kept
    start, end = kept[0].second, kept[-1].second
    width = (end - start + 1) / limit
    bins = defaultdict(list)
    for f in kept:
        bins[int((f.second - start) / width)].append(f)
    selected = {}
    for idx, group in bins.items():
        center = start + (idx + .5) * width
        best = max(group, key=lambda f: min(f.change, 65) - 16 * abs(f.second - center) / width)
        selected[best.second] = best
    # 去重后可能留下空区间，将空余名额分给尚未选中的变化画面。
    for f in sorted(kept, key=lambda f: -f.change):
        if len(selected) >= limit:
            break
        selected[f.second] = f
    return sorted(selected.values(), key=lambda f: f.second)


def save_selected(sprite: Path, selected: list[Candidate], out_dir: Path) -> dict[float, Path]:
    paths = {}
    with Image.open(sprite) as image:
        for f in selected:
            path = out_dir / f'preview-{f.position}.jpg'
            image.crop(f.box).convert('RGB').save(path, format='JPEG', quality=85)
            paths[float(f.second)] = path
    return paths
