"""画面采样取不了帧时，要说清是缺 ffmpeg、缺视频来源，还是 ffmpeg 解不出来。

用户报障原文：「日志全是 视觉：取帧失败（ffmpeg 或视频源不可用），但是我是有 ff 的」
——装没装 ffmpeg 与有没有本地视频来源是两回事，文案必须分开。
"""

import asyncio
import pathlib
import shutil
import sys

import pytest

from gaze.config import Config, VisionSettings, load_config
from gaze.vision.sampler import FFmpegFrameFetcher, run_visual_stage, VisualResult
from gaze.vision.sampler import Transcript


def settings(**kwargs) -> VisionSettings:
    base = dict(enabled=True, max_frames=6, min_interval_sec=10, scene_detect=True,
                frame_long_edge=720, frames_per_request=2,
                run_when_transcript_chars_below=1500,
                run_when_subtitle_coverage_below=0.45)
    base.update(kwargs)
    return VisionSettings(**base)


def test_missing_ffmpeg_is_reported_as_such(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    fetcher = FFmpegFrameFetcher(video_dir="/videos")
    reason = fetcher.unavailable_reason()
    assert reason and "未找到 ffmpeg" in reason
    assert "/videos" not in reason  # 有视频来源，缺的是 ffmpeg
    assert fetcher.available is False


def test_missing_video_source_is_reported_separately(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    fetcher = FFmpegFrameFetcher()
    reason = fetcher.unavailable_reason()
    assert reason and "视频来源" in reason and "未找到 ffmpeg" not in reason
    assert fetcher.available is False


def test_custom_ffmpeg_path_is_honoured(monkeypatch):
    seen = {}

    def fake_which(name):
        seen["name"] = name
        return "/opt/ffmpeg/bin/ffmpeg" if name == "/opt/ffmpeg/bin/ffmpeg" else None

    monkeypatch.setattr(shutil, "which", fake_which)
    fetcher = FFmpegFrameFetcher(video_dir="/videos", ffmpeg="/opt/ffmpeg/bin/ffmpeg")
    assert fetcher.available is True          # 解析发生在访问 available 时
    assert seen["name"] == "/opt/ffmpeg/bin/ffmpeg"
    assert fetcher.unavailable_reason() is None


def test_environment_probe_reports_source_and_version(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")

    class Result:
        stdout = b"ffmpeg version 8.1.1 Copyright (c) 2000-2026\nbuilt with gcc"

    monkeypatch.setattr("subprocess.run", lambda *a, **k: Result())
    info = FFmpegFrameFetcher(video_dir="/videos").describe_environment()
    assert info["ffmpeg"] == "/usr/bin/ffmpeg"
    assert info["ffmpeg_version"].startswith("ffmpeg version 8.1.1")
    assert info["video_source"] == "dir"
    assert info["ready"] is True and info["reason"] == ""


def test_missing_video_file_is_named_in_the_error(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    fetcher = FFmpegFrameFetcher(video_dir=str(tmp_path))
    assert asyncio.run(fetcher.fetch("BV1demo0001", [1.0], tmp_path / "out")) == {}
    assert "没有 BV1demo0001.mp4" in fetcher.last_error


def test_ffmpeg_failure_detail_replaces_the_generic_message(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    video = tmp_path / "BV1demo0002.mp4"
    video.write_bytes(b"not a real video")

    async def fake_run(cmd, **kwargs):
        return 1, b"[mov,mp4] moov atom not found\n"

    monkeypatch.setattr("gaze.vision.sampler._run_command", fake_run)
    fetcher = FFmpegFrameFetcher(video_dir=str(tmp_path))
    assert asyncio.run(fetcher.fetch("BV1demo0002", [1.0], tmp_path / "out")) == {}
    assert "moov atom not found" in fetcher.last_error


def test_visual_stage_returns_the_specific_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    fetcher = FFmpegFrameFetcher()
    transcript = Transcript(bvid="BV1demo0003", source="cc", text="文本", segments=[])
    class FakeLLM:
        has_vision = True

    result = asyncio.run(run_visual_stage(
        llm=FakeLLM(), settings=settings(), bvid="BV1demo0003", title="t", up_name="u",
        duration=600, transcript=transcript, watched_seconds=600,
        frame_fetcher=fetcher, out_dir=tmp_path,
    ))
    assert isinstance(result, VisualResult)
    assert "视频来源" in result.skipped_reason
    assert "ffmpeg 或视频源不可用" not in result.skipped_reason


def test_config_reads_video_source_and_ffmpeg(tmp_path, monkeypatch):
    from gaze.config import _ENV_OVERRIDES

    for name in _ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text('[vision]\nvideo_dir = "/videos"\nffmpeg = "/opt/ffmpeg"\n', encoding="utf-8")
    cfg = load_config(path)
    assert cfg.vision.video_dir == "/videos"
    assert cfg.vision.ffmpeg == "/opt/ffmpeg"

    monkeypatch.setenv("GAZE_VIDEO_CMD", "yt-dlp -o {out} {bvid}")
    cfg = load_config(path)
    assert cfg.vision.video_cmd.startswith("yt-dlp")


def test_service_logs_the_reason_only_once(monkeypatch, tmp_path):
    from gaze.service import DigestService
    from gaze.store import Store

    monkeypatch.setattr(shutil, "which", lambda name: None)
    data = tmp_path / "data"
    data.mkdir()
    conf = tmp_path / "config.toml"
    conf.write_text('[general]\ntimezone = "UTC"\ndata_dir = "./data"\n', encoding="utf-8")
    cfg = load_config(conf)
    logs = []
    service = DigestService(cfg, progress=logs.append)
    try:
        transcript = Transcript(bvid="BV1demo0004", source="cc", text="", segments=[])
        assert service._needs_visual(transcript) is False
        assert service._needs_visual(transcript) is False
    finally:
        service.store.close()
    visual_logs = [line for line in logs if "视觉" in line]
    assert len(visual_logs) == 1, visual_logs
    # 默认来源是官方预览图：缺登录信息就是这一条原因
    assert "SESSDATA" in visual_logs[0]


def test_state_payload_exposes_vision_environment(monkeypatch, tmp_path):
    from gaze.web import app as webapp

    path = tmp_path / "config.toml"
    path.write_text('[general]\ntimezone = "UTC"\n', encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    webapp._VISION_ENV_CACHE.update({"at": 0.0, "key": None, "value": None})
    info = webapp._vision_environment()
    assert info["ffmpeg"] == "/usr/bin/ffmpeg"
    # 默认来源是官方预览图：没有登录信息时原因应指向 SESSDATA，而不是「视频来源」
    assert info["video_source"] == "snapshot"
    assert info["ready"] is False and "登录信息" in info["reason"]
    assert info["enabled"] is True


def test_ui_shows_the_vision_environment_hint():
    root = pathlib.Path(__file__).resolve().parents[1]
    html = (root / "gaze/web/ui.html").read_text(encoding="utf-8")
    js = (root / "gaze/web/assets/ui.js").read_text(encoding="utf-8")
    assert 'id="visionEnvHint"' in html
    assert "function renderVisionEnv" in js
    assert "renderVisionEnv(st.vision_env)" in js
    assert "ffmpeg 或视频源不可用" not in js