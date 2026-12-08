"""demo 不许污染真实库。"""
import asyncio
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _run(args, cwd):
    return subprocess.run(
        [sys.executable, "-m", "gaze.cli", *args],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def test_demo_refuses_to_write_into_real_database(tmp_path):
    """库里有真实记录时，demo 必须拒绝写入而不是污染。"""
    from gaze.config import load_config
    from gaze.store import Store, WatchEvent

    data_dir = tmp_path / "real"
    cfg = load_config(overrides={"general": {"data_dir": str(data_dir)}})
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    store.upsert_events([WatchEvent(
        bvid="BV1" + "real12345", aid=1, title="真实视频", up_name="真实UP",
        up_mid=1, cover_url="", duration=600, video_time=300,
        view_at=1700000000, local_date="2026-12-07", progress=300,
    )])
    store.close()

    result = _run(["demo", "--out", str(data_dir)], ROOT)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "拒绝写入" in result.stdout

    # 真实记录必须完好，且没有混入 demo
    store = Store(cfg.db_path)
    try:
        assert len(store.events_for_date("2026-12-07")) == 1
        assert store.events_for_date("2026-12-07")[0].bvid == "BV1" + "real12345"
    finally:
        store.close()


def test_demo_bvid_prefix_constant():
    from gaze.demo import DEMO_BVID_PREFIX, build_demo_fixtures

    fixtures = build_demo_fixtures()
    for ev in fixtures["events"]:
        assert ev["bvid"].startswith(DEMO_BVID_PREFIX)