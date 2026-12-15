"""Dynamic preview budgets and long-video coverage without a network or a model."""
from dataclasses import replace

import pytest
from PIL import Image

from gaze.config import load_config
from gaze.vision.selection import Candidate, candidate_groups, frame_budget, select
from gaze.vision.snapshot import SnapshotSheet


@pytest.fixture
def vision(tmp_path):
    path = tmp_path / 'empty.toml'
    path.write_text('[vision]\n', encoding='utf8')
    return load_config(path).vision


@pytest.mark.parametrize('seconds,expected', [
    (60, (4, 6, 8)), (61, (4, 8, 12)), (300, (6, 12, 16)), (600, (8, 16, 20)),
    (1200, (8, 20, 28)), (1800, (12, 24, 36)), (3600, (16, 32, 48)),
    (7200, (20, 40, 64)), (7201, (24, 48, 80)),
])
def test_duration_bands_and_subtitles(vision, seconds, expected):
    assert tuple(frame_budget(vision, seconds, text, coverage)[0]
                 for text, coverage in ((True, .8), (True, .79), (False, 1))) == expected


@pytest.mark.parametrize('mode,limit,expected', [
    ('economy',32,24), ('balanced',80,48), ('detailed',120,72), ('custom',95,95),
    ('balanced',12,12), ('detailed',20,20),
])
def test_profile_budget_and_old_cap(vision, mode, limit, expected):
    cfg = replace(vision, sampling_profile=mode, max_frames=limit)
    assert frame_budget(cfg, 3600, False, 0)[0] == expected
    cfg.scene_detect = False
    assert frame_budget(cfg, 60, True, 1)[0] == limit


def test_presets_default_caps(tmp_path):
    path = tmp_path / 'settings.toml'
    for mode, limit in [('economy',32), ('balanced',80), ('detailed',120), ('custom',12)]:
        path.write_text(f'[vision]\nsampling_profile="{mode}"\n', encoding='utf8')
        cfg = load_config(path).vision
        assert cfg.max_frames == limit
        assert frame_budget(cfg, 10000, False, 0)[0] == limit


def hour(static_sections):
    result = []
    for idx in range(720):
        color = (85, 85, 85) if idx // 120 in static_sections else (
            idx // 5 % 5 * 60, idx % 5 * 60, idx // 25 % 5 * 60)
        result.append(Candidate(idx * 5, idx, (0, 0, 32, 18), Image.new('RGB', (32, 18), color)))
    return result


def test_quiet_sections_leave_budget_for_busy_sections():
    frames = hour({0, 2, 5})
    chosen, removed = select(frames, 36, True, True, 3600)
    counts = [sum(f.second // 600 == i for f in chosen) for i in range(6)]
    assert counts == [1, 11, 1, 11, 11, 1] and removed == 357
    assert len({f.position for f in chosen}) == len(chosen)
    assert [f.second for f in chosen] == sorted(f.second for f in chosen)


def test_two_hour_candidates_and_low_budget_do_not_lose_tail():
    sheet = SnapshotSheet(('url',) * 15, tuple(range(0,7200,5)), (10,10), (480,270))
    assert sum(map(len, candidate_groups(sheet,10,0).values())) == 1440
    chosen, _ = select(hour(set()), 3, True, True, 3600)
    assert [f.second // 1200 for f in chosen] == [0,1,2]
    chosen, _ = select(hour(set(range(6))), 48, True, True, 3600)
    assert len(chosen) == 6
