"""官方预览图取帧：结构解析、最近帧对齐、Pillow 裁图与缓存。

不联网、不需要 ffmpeg：接口与雪碧图用 httpx.MockTransport 模拟，
雪碧图用 Pillow 现场生成，裁出来的格子按像素颜色验证。
"""

import asyncio
import io
import pathlib

import httpx
import pytest
from PIL import Image

from gaze.config import BilibiliSettings, load_config
from gaze.vision.snapshot import (
    NO_SNAPSHOT_CODES,
    BilibiliSnapshotFetcher,
    SnapshotSheet,
    normalize_sprite_url,
)

TILE = (40, 20)
GRID = (5, 2)


def bili(sessdata="synthetic-cookie") -> BilibiliSettings:
    return BilibiliSettings(
        sessdata=sessdata, bili_jct="", buvid3="",
        request_interval=0.0, request_jitter=0.0, max_concurrency=1,
        max_retries=1, timeout=10.0, risk_policy="backoff",
    )


def sheet(seconds=(0, 5, 10, 15, 20)) -> SnapshotSheet:
    images = tuple("https://i0.hdslb.com/s{}.jpg".format(i) for i in range(2))
    return SnapshotSheet(images, tuple(seconds), GRID, TILE)


def make_sprite() -> bytes:
    """生成 5×2 的雪碧图，每格颜色唯一，便于断言裁到了正确格子。"""
    image = Image.new("RGB", (GRID[0] * TILE[0], GRID[1] * TILE[1]), (0, 0, 0))
    for row in range(GRID[1]):
        for col in range(GRID[0]):
            color = (col * 40 + 10, row * 80 + 10, 60)
            box = (col * TILE[0], row * TILE[1], (col + 1) * TILE[0], (row + 1) * TILE[1])
            image.paste(color, box)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def test_nearest_position_picks_closest_index():
    s = sheet()
    assert s.nearest_position(0.4) == 0
    assert s.nearest_position(7) == 1
    assert s.nearest_position(13) == 3   # |13-10|=3 > |13-15|=2
    assert s.nearest_position(999) == 4


def test_locate_maps_position_to_sheet_and_cell():
    s = SnapshotSheet(("a", "b"), tuple(range(12)), grid=(5, 2), tile=TILE)
    assert s.per_sheet == 10
    assert s.locate(0) == (0, 0, 0, 0)
    assert s.locate(4) == (0, 4, 0, 4)
    assert s.locate(6) == (0, 1, 1, 6)
    assert s.locate(10) == (1, 0, 0, 0)


def test_protocol_relative_sprite_urls_get_https():
    assert normalize_sprite_url("//i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert normalize_sprite_url("https://i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert normalize_sprite_url("") == ""


def videoshot_payload(**overrides):
    data = {
        "code": 0,
        "message": "OK",
        "data": {
            "image": ["//i0.hdslb.com/s0.jpg", "//i0.hdslb.com/s1.jpg"],
            "index": [0, 5, 10, 15, 20],
            "img_x_len": GRID[0],
            "img_y_len": GRID[1],
            "img_x_size": TILE[0],
            "img_y_size": TILE[1],
        },
    }
    data.update(overrides)
    return data


def make_client(payload, sprite_bytes=None, sprite_status=200, calls=None):
    sprite_bytes = sprite_bytes if sprite_bytes is not None else make_sprite()

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        if request.url.path.endswith("/x/player/videoshot"):
            return httpx.Response(200, json=payload)
        return httpx.Response(sprite_status, content=sprite_bytes)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)


def test_fetch_crops_each_timestamp_from_the_right_cell(tmp_path):
    client = make_client(videoshot_payload())
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    frames = asyncio.run(fetcher.fetch("BV1demo0001", [0.0, 7.0, 13.0], tmp_path / "out"))
    assert set(frames) == {0.0, 7.0, 13.0}
    # 0 秒→(0,0)、7 秒→第 1 格(列1)、13 秒→第 3 格(列3)
    # index = [0, 5, 10, 15, 20]：0 秒→第 0 格、7 秒→第 1 格、13 秒→第 3 格
    expected = {0.0: (0, 0), 7.0: (1, 0), 13.0: (3, 0)}
    for ts, path in frames.items():
        with Image.open(path) as image:
            assert image.size == TILE
            pixel = image.getpixel((TILE[0] // 2, TILE[1] // 2))
        want_x, want_y = expected[ts]
        assert abs(pixel[0] - (want_x * 40 + 10)) <= 12, (ts, pixel)
        assert abs(pixel[1] - (want_y * 80 + 10)) <= 12, (ts, pixel)
    sprites = list((tmp_path / "cache" / "snapshots").glob("*.jpg"))
    assert len(sprites) == 1, "同一张雪碧图只下载一次"


def test_second_fetch_reuses_cached_sprite(tmp_path):
    http_calls = []
    client = make_client(videoshot_payload(), calls=http_calls)
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    asyncio.run(fetcher.fetch("BV1demo0002", [1.0], tmp_path / "out"))
    fetcher._sheets.clear()
    asyncio.run(fetcher.fetch("BV1demo0002", [1.0], tmp_path / "out"))
    sprite_calls = [url for url in http_calls if url.endswith(".jpg")]
    assert len(sprite_calls) == 1, "第二次不应再下载同一张雪碧图"


def test_missing_snapshot_is_reported_not_raised(tmp_path):
    client = make_client({"code": -404, "message": "啥都木有", "data": None})
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    assert asyncio.run(fetcher.fetch("BV1demo0003", [1.0], tmp_path / "out")) == {}
    assert "预览图" in fetcher.last_error
    assert -404 in NO_SNAPSHOT_CODES


def test_risk_control_has_its_own_message(tmp_path):
    client = make_client({"code": -412, "message": "请求被拦截", "data": None})
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    assert asyncio.run(fetcher.fetch("BV1demo0004", [1.0], tmp_path / "out")) == {}
    assert "风控" in fetcher.last_error


def test_without_login_the_reason_is_explicit():
    fetcher = BilibiliSnapshotFetcher(bili(sessdata=""), pathlib.Path("/tmp"))
    assert fetcher.unavailable_reason().startswith("画面采样需要 B 站登录信息")
    assert fetcher.available is False


def test_without_pillow_the_reason_is_explicit(monkeypatch):
    fetcher = BilibiliSnapshotFetcher(bili(), pathlib.Path("/tmp"))
    monkeypatch.setattr(type(fetcher), "_pillow", staticmethod(lambda: None))
    assert "Pillow" in fetcher.unavailable_reason()
    assert fetcher.available is False


def test_no_ffmpeg_needed_anywhere(monkeypatch):
    """回归：裁图不再调用 ffmpeg，PATH 里没有 ffmpeg 也照常工作。"""
    monkeypatch.setattr("shutil.which", lambda name: None)
    fetcher = BilibiliSnapshotFetcher(bili(), pathlib.Path("/tmp"))
    assert fetcher.available is True
    assert fetcher.unavailable_reason() is None


def test_environment_defaults_to_snapshot_source(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES
    from gaze.vision.env import describe_vision_environment

    for name in _ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    conf = tmp_path / "config.toml"
    conf.write_text('[general]\ntimezone = "UTC"\n', encoding="utf-8")
    cfg = load_config(conf)
    info = describe_vision_environment(cfg.vision, cfg.bilibili)
    assert info["video_source"] == "snapshot"
    assert info["ready"] is False and "登录信息" in info["reason"]

    conf.write_text('[general]\ntimezone = "UTC"\n[bilibili]\nsessdata = "synthetic"\n',
                    encoding="utf-8")
    cfg = load_config(conf)
    info = describe_vision_environment(cfg.vision, cfg.bilibili)
    assert info["ready"] is True and info["reason"] == ""


def test_service_defaults_to_snapshot_fetcher(tmp_path, monkeypatch):
    from gaze.service import DigestService
    from gaze.vision.snapshot import BilibiliSnapshotFetcher as Snapshot

    conf = tmp_path / "config.toml"
    conf.write_text('[general]\ntimezone = "UTC"\ndata_dir = "./data"\n', encoding="utf-8")
    cfg = load_config(conf)
    service = DigestService(cfg, progress=lambda line: None)
    try:
        assert isinstance(service.frame_fetcher, Snapshot)
    finally:
        service.store.close()


def test_ui_status_is_a_single_short_line():
    root = pathlib.Path(__file__).resolve().parents[1]
    html = (root / "gaze/web/ui.html").read_text(encoding="utf-8")
    js = (root / "gaze/web/assets/ui.js").read_text(encoding="utf-8")
    assert "用 B 站官方预览图理解画面" in html
    assert "官方预览图 · 可用" in js
    assert "不需要下载视频" in html
    # 设置页不再讲 ffmpeg / 视频来源那一长串
    start = js.index("function renderVisionEnv(")
    end = js.index("function renderScheduleStatus(")
    body = js[start:end]
    assert "ffmpeg" not in body and "视频来源" not in body