import asyncio
import json

import httpx
import pytest

from gaze.config import load_config
from gaze.llm.client import LLMClient, LLMError, extract_json
from gaze.summarize.video import VideoSummarizer
from gaze.vision.sampler import Transcript


def test_partial_object_never_returns_inner_list():
    with pytest.raises(LLMError):
        extract_json('{"tags":["example"],"summary":"unfinished')
    assert extract_json('结果 [{"ok":true}] 完') == [{'ok': True}]


@pytest.mark.parametrize('recover', [True, False])
def test_no_subtitle_repair_and_usage(recover):
    settings = load_config(overrides={'llm': {'api_key': 'fake', 'max_tokens': 4096,
                                             'max_daily_tokens': 0}}).llm
    events, payloads = [], []

    def handle(request):
        payloads.append(json.loads(request.content))
        success = recover and len(payloads) == 2
        content = '{"summary":"完成"}' if success else '{"tags":[],"summary":"private-fragment'
        return httpx.Response(200, json={
            'choices': [{'finish_reason': 'stop' if success else 'length', 'message': {'content': content}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 50 if success else 2048},
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            llm = LLMClient(settings, client=http, on_event=events.append)
            result = await VideoSummarizer(llm, settings).summarize(
                meta={'title': 'sample'}, transcript=Transcript(bvid='sample', source='none',
                                                              language='', text='', segments=[], coverage=0))
            assert result.token_usage == llm.usage.as_dict()
            assert result.token_usage['completion_tokens'] == (2098 if recover else 4096)
            assert result.status == ('done' if recover else 'partial')
            assert 'private-fragment' not in result.summary + result.error

    asyncio.run(run())
    assert [p['max_tokens'] for p in payloads] == [2048, 2048]
    assert 'private-fragment' not in str(payloads) + str(events)
    assert '被截断' in events[0] and ('重试成功' if recover else '重试失败') in events[1]
    assert payloads[1]['messages'][-1]['content'].startswith(payloads[0]['messages'][-1]['content'])
