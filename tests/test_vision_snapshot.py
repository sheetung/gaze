"""官方预览图取帧：结构解析、最近帧对齐、裁图与缓存。

不联网：用 httpx.MockTransport 模拟接口与雪碧图，ffmpeg 裁图用桩函数。
"""

import asyncio
import json
import pathlib

import httpx
import pytest

from gaze.config import BilibiliSettings, load_config
from gaze.vision.snapshot import (
    NO_SNAPSHOT_CODES,
    BilibiliSnapshotFetcher,
    SnapshotSheet,
    normalize_sprite_url,
)


def bili(sessdata="synthetic-cookie") -> BilibiliSettings:
    return BilibiliSettings(
        sessdata=sessdata, bili_jct="", buvid3="",
        request_interval=0.0, request_jitter=0.0, max_concurrency=1,
        max_retries=1, timeout=10.0, risk_policy="backoff",
    )


def sheet(seconds=(0, 5, 10, 15, 20), grid=(5, 2), tile=(480, 270)) -> SnapshotSheet:
    images = tuple("https://i0.hdslb.com/s{}.jpg".format(i) for i in range(2))
    return SnapshotSheet(images, tuple(seconds), grid, tile)


def test_nearest_position_picks_closest_index():
    s = sheet()
    assert s.nearest_position(0.4) == 0
    assert s.nearest_position(7) == 1     # 5 与 10 之间偏 5
    assert s.nearest_position(13) == 3    # |13-10|=3 > |13-15|=2
    assert s.nearest_position(999) == 4   # 超出范围取最后一帧


def test_locate_maps_position_to_sheet_and_cell():
    s = SnapshotSheet(("a", "b"), (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
                      grid=(5, 2), tile=(480, 270))
    assert s.per_sheet == 10
    assert s.locate(0) == (0, 0, 0, 0)
    assert s.locate(4) == (0, 4, 0, 4)
    assert s.locate(6) == (0, 1, 1, 6)
    assert s.locate(10) == (1, 0, 0, 0)


def test_protocol_relative_sprite_urls_get_https():
    assert normalize_sprite_url("//i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert normalize_sprite_url("https://i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert normalize_sprite_url("") == ""


def make_client(payload, sprite_bytes=b"\xff\xd8\xff fake-jpeg", sprite_status=200,
                calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url.path))
        if request.url.path.endswith("/x/player/videoshot"):
            return httpx.Response(200, json=payload)
        return httpx.Response(sprite_status, content=sprite_bytes)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)


def videoshot_payload(**overrides):
    data = {
        "code": 0,
        "message": "OK",
        "data": {
            "image": ["//i0.hdslb.com/s0.jpg", "//i0.hdslb.com/s1.jpg"],
            "index": [0, 5, 10, 15, 20],
            "img_x_len": 5,
            "img_y_len": 2,
            "img_x_size": 480,
            "img_y_size": 270,
        },
    }
    data.update(overrides)
    return data


def fake_ffmpeg(monkeypatch, frames_dir):
    """裁图桩：只写一个非空文件，验证调用与缓存逻辑。"""
    calls = []

    async def run(cmd, **kwargs):
        calls.append(cmd)
        out = pathlib.Path(cmd[-1])
        out.write_bytes(b"frame")
        return 0, b""

    monkeypatch.setattr("gaze.vision.snapshot._run_command", run)
    return calls


def test_fetch_returns_one_frame_per_timestamp_with_cache(tmp_path, monkeypatch):
    calls = fake_ffmpeg(monkeypatch, tmp_path)
    client = make_client(videoshot_payload(), calls=None)
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", ffmpeg="ffmpeg", client=client)
    monkeypatch.setattr(type(fetcher), "ffmpeg_path", property(lambda self: "/usr/bin/ffmpeg"))
    frames = asyncio.run(fetcher.fetch("BV1demo0001", [0.5, 7.0, 13.0], tmp_path / "out"))
    assert set(frames) == {0.5, 7.0, 13.0}
    assert all(path.is_file() for path in frames.values())
    # 0.5/7/13 秒 → 第 0/1/2 格，都在第一张图上：雪碧图只裁一次下载
    sprites = list((tmp_path / "cache" / "snapshots").glob("*.jpg"))
    assert len(sprites) == 1
    assert len(calls) == 3
    crop = calls[0][calls[0].index("-vf") + 1]
    assert crop == "crop=480:270:0:0"
    crop2 = calls[1][calls[1].index("-vf") + 1]
    assert crop2 == "crop=480:270:480:0"


def test_second_fetch_reuses_cached_sprite(tmp_path, monkeypatch):
    fake_ffmpeg(monkeypatch, tmp_path)
    http_calls = []
    client = make_client(videoshot_payload(), calls=http_calls)
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    monkeypatch.setattr(type(fetcher), "ffmpeg_path", property(lambda self: "/usr/bin/ffmpeg"))
    fetcher._sheets.clear()
    asyncio.run(fetcher.fetch("BV1demo0002", [1.0], tmp_path / "out"))
    downloads = [call for call in http_calls if call.count("/") == 1 and call.endswith(".jpg")]
    fetcher._sheets.clear()
    asyncio.run(fetcher.fetch("BV1demo0002", [1.0], tmp_path / "out"))
    after = [call for call in http_calls if call.count("/") == 1 and call.endswith(".jpg")]
    assert len(after) == len(downloads), "第二次不应再下载同一张雪碧图"


def test_missing_snapshot_is_reported_not_raised(tmp_path, monkeypatch):
    fake_ffmpeg(monkeypatch, tmp_path)
    client = make_client({"code": -404, "message": "啥都木有", "data": None})
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    monkeypatch.setattr(type(fetcher), "ffmpeg_path", property(lambda self: "/usr/bin/ffmpeg"))
    assert asyncio.run(fetcher.fetch("BV1demo0003", [1.0], tmp_path / "out")) == {}
    assert "预览图" in fetcher.last_error
    assert -404 in NO_SNAPSHOT_CODES


def test_risk_control_has_its_own_message(tmp_path, monkeypatch):
    fake_ffmpeg(monkeypatch, tmp_path)
    client = make_client({"code": -412, "message": "请求被拦截", "data": None})
    fetcher = BilibiliSnapshotFetcher(bili(), tmp_path / "cache", client=client)
    monkeypatch.setattr(type(fetcher), "ffmpeg_path", property(lambda self: "/usr/bin/ffmpeg"))
    assert asyncio.run(fetcher.fetch("BV1demo0004", [1.0], tmp_path / "out")) == {}
    assert "风控" in fetcher.last_error


def test_without_login_or_ffmpeg_the_reason_is_explicit(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")
    assert BilibiliSnapshotFetcher(bili(sessdata=""), pathlib.Path("/tmp")).unavailable_reason().startswith(
        "画面采样需要 B 站登录信息")
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert "ffmpeg" in BilibiliSnapshotFetcher(bili(), pathlib.Path("/tmp")).unavailable_reason()


def test_environment_defaults_to_snapshot_source(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES
    from gaze.vision.env import describe_vision_environment

    for name in _ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")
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


def test_ui_mentions_official_preview_images():
    root = pathlib.Path(__file__).resolve().parents[1]
    html = (root / "gaze/web/ui.html").read_text(encoding="utf-8")
    js = (root / "gaze/web/assets/ui.js").read_text(encoding="utf-8")
    assert "官方预览图" in html
    assert 'info.video_source==="snapshot"' in js
    assert "不下载视频" in js