"""Exercise the new entry point with neither live services nor viewing events."""
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from gaze.config import _ENV_OVERRIDES, load_config
from gaze.core.media import AnalysisRequest, FrameSource, Materials, MediaIdentity, MediaMetadata, TextEvidence
from gaze.llm.client import LLMClient
from gaze.providers.bilibili import BilibiliProvider, request_bvid
from gaze.services.video import VideoAnalyzer
from gaze.store import Store
from gaze.transcript.pipeline import AudioFetcher, TranscriptService


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in _ENV_OVERRIDES:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / 'config.toml'
    path.write_text('[general]\ndata_dir="./data"\n[llm]\napi_key="test"\nvision_model="vision"\n'
                    '[vision]\nenabled=true\nmax_frames=2\n', encoding='utf8')
    cfg = load_config(path)
    cfg.ensure_dirs()
    assert not cfg.bilibili.has_login
    return cfg


class FixtureProvider:
    def __init__(self, material):
        self.material = material

    async def prepare(self, request):
        return self.material


def test_analyzer_imports_without_platform_or_store():
    # A fresh interpreter catches indirect platform imports hidden by other tests.
    subprocess.run([sys.executable, '-c', 'import sys, gaze.services.video; '
                    'assert not {"gaze.fetch.bilibili", "gaze.providers.bilibili", "gaze.store", '
                    '"gaze.vision.snapshot", "gaze.web.app"}.intersection(sys.modules)'],
                   cwd=Path(__file__).resolve().parents[1], check=True)


def test_acquisition_rejects_unsupported_sources_and_parts():
    key = 'BV1demo0001'
    assert request_bvid(MediaIdentity('bilibili', key)) == key
    for identity in (MediaIdentity('other', key), MediaIdentity('bilibili', key, 'part-2'),
                     MediaIdentity('bilibili', '../escape')):
        with pytest.raises(ValueError):
            request_bvid(identity)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['text', 'overrun', 'empty'])
async def test_non_platform_analysis(settings, tmp_path, mode):
    identity = MediaIdentity('fixture', 'episode:42', 'lesson-3')
    request = AnalysisRequest(identity)
    events, models = [], []

    class Frames:
        async def fetch(self, key, points, out_dir):
            assert key == 'safe-key'
            frame = out_dir / 'frame.jpg'
            frame.write_bytes(b'jpeg')
            return {t: frame for t in points}

    text = TextEvidence('text', 'unique-material ' * 120, [
        {'start': 0, 'end': 3659 if mode == 'overrun' else 1660, 'text': 'unique-material ' * 120}
    ], .94)
    source = FrameSource(Frames(), 'safe-key', tmp_path / 'frames') if mode == 'overrun' else None
    material = Materials(MediaMetadata(identity, 'Example', duration=1660),
                         TextEvidence() if mode == 'empty' else text, source)

    def respond(req):
        body = json.loads(req.content)
        models.append(body['model'])
        assert ('unique-material' in str(body)) == (mode == 'text')
        result = {'summary': 'summary', 'one_liner': 'short', 'segments': [{'visual': 'demo'}]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(result)}}],
                                         'usage': {'prompt_tokens': 5, 'completion_tokens': 3}})

    engine = VideoAnalyzer(settings.llm, settings.vision, lambda *a, **kw: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        llm = LLMClient(settings.llm, client=client, on_usage=events.append)
        output = await engine.analyze(request, FixtureProvider(material), llm)
        assert output.digest.summary == 'summary' and output.digest.status == 'done'
        assert ('vision' in models) == (mode == 'overrun')
        assert len(events) == len(models) and models
        assert not settings.db_path.exists()
        with pytest.raises(ValueError, match='标识'):
            await engine.analyze(AnalysisRequest(MediaIdentity('fixture', 'wrong')), FixtureProvider(material), llm)


@pytest.mark.asyncio
async def test_existing_cache_without_history_or_credentials(settings):
    identity = MediaIdentity('bilibili', 'BV1demo0001')
    with Store(settings.db_path) as store:
        store.save_video_meta(identity.external_id, {'title': 'cached', 'duration': 180})
        store.save_transcript(identity.external_id, source='ai', text='字' * 120, language='zh')
        provider = BilibiliProvider(None, store, TranscriptService(settings), AudioFetcher(), None,
                                    settings.cache_dir, lambda *a: None)
        result = await provider.prepare(AnalysisRequest(identity))
        assert result.transcript.chars == 120 and result.metadata.title == 'cached'
        assert store.dates_with_events() == []
        assert store.stats_between('2000-01-01', '2099-12-31')['videos'] == 0
