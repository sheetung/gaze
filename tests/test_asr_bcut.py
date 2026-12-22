"""只使用合成字节和 MockTransport。"""

import asyncio
import json

import httpx
import pytest

from gaze.asr import bcut

pytestmark = pytest.mark.asyncio
BASE = 'https://member.bilibili.com/x/bcut/rubick-interface'
BOSS = 'https://jssz-boss.biliapi.net'


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / 'fixture.m4a'
    path.write_bytes(b'12345')
    return path


def ok(data):
    return httpx.Response(200, json={'code': 0, 'data': data}, headers={'Set-Cookie': 'test=no'})


@pytest.fixture
def replies(monkeypatch):
    monkeypatch.setattr(bcut, 'POLL_INTERVAL', 0)
    return [
        ok({'upload_urls': ['http://jssz-boss.biliapi.net/a?q=mock', BOSS + '/b'],
            'size': 5, 'per_size': 3, 'in_boss_key': 'key', 'resource_id': 11, 'upload_id': 'id'}),
        httpx.Response(200, headers={'etag': '"one"', 'Set-Cookie': 'test=no'}),
        httpx.Response(200, headers={'ETag': 'two'}),
        ok({'download_url': BOSS + '/file'}), ok({'task_id': 'job'}), ok({'state': 2}),
        ok({'state': 4, 'result': json.dumps({'utterances': [
            {'start_time': 120, 'end_time': 3700123, 'transcript': ' 样例 '},
        ]})}),
    ]


async def test_protocol(audio, replies, caplog):
    seen = []

    def handler(req):
        seen.append(req)
        return replies.pop(0)

    caplog.set_level('INFO')
    result = await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(handler))
    assert result == [{'start': 0.12, 'end': 3700.123, 'text': '样例'}]
    assert [(r.method, str(r.url)) for r in seen] == [
        ('POST', BASE + '/resource/create'), ('PUT', BOSS + '/a?q=mock'), ('PUT', BOSS + '/b'),
        ('POST', BASE + '/resource/create/complete'), ('POST', BASE + '/task'),
        *[('GET', BASE + '/task/result?model_id=7&task_id=job')] * 2,
    ]
    assert all(not {'authorization', 'cookie', 'proxy-authorization'} & set(r.headers) for r in seen)
    assert 'q=mock' not in caplog.text
    assert json.loads(seen[0].content) == {'type': 2, 'name': 'audio.m4a', 'size': 5,
                                          'ResourceFileType': 'm4a', 'model_id': '8'}
    assert [r.content for r in seen[1:3]] == [b'123', b'45']
    assert json.loads(seen[3].content) == {'InBossKey': 'key', 'ResourceId': 11, 'UploadId': 'id',
                                          'model_id': '8', 'Etags': 'one,two'}
    assert json.loads(seen[4].content) == {'resource': BOSS + '/file', 'model_id': '8'}


async def test_distinct_resource_host_and_progress(audio,replies,monkeypatch):
    from types import SimpleNamespace
    messages, seen = [], []
    resource = 'http://jssz-boss.bilibili.co/audio?private=1'
    replies[3] = ok({'download_url':resource})
    ticks = iter([1, 12])
    monkeypatch.setattr(bcut,'time',SimpleNamespace(monotonic=lambda: next(ticks)))
    def handler(req):
        seen.append(req)
        return replies.pop(0)
    await bcut.transcribe(audio,lambda:False,transport=httpx.MockTransport(handler),progress=messages.append)
    assert json.loads(seen[4].content)['resource']==resource.replace('http:', 'https:')
    assert all(r.url.scheme=='https' and r.url.host!='jssz-boss.bilibili.co' for r in seen)
    assert any('1/2 片 · 60%' in m for m in messages)
    assert any('已等待 11 秒' in m for m in messages)
    assert 'private' not in str(messages) and '样例' not in str(messages)


@pytest.mark.parametrize('index,response,expected', [
    (0,ok({'upload_urls':['https://jssz-boss.bilibili.co/a']*2,'size':5,'per_size':3}),'校验上传节点'),
    (1,httpx.Response(403,text='private'),'上传分片 1/2：HTTP 403'),
    (3,ok({'download_url':'http://jssz-boss.bilibili.co.invalid/private'}),'校验合并资源地址'),
    (4,httpx.Response(200,json={'code':-7,'message':'private'}),'创建识别任务：服务代码 -7'),
    (5,ok({'state':3}),'服务端识别失败'),
])
async def test_safe_stage_error(audio,replies,index,response,expected):
    replies[index]=response
    with pytest.raises(bcut.OnlineFailure) as error:
        await bcut.transcribe(audio,lambda:False,transport=httpx.MockTransport(lambda req:replies.pop(0)))
    assert expected in error.value.detail and 'private' not in error.value.detail


async def test_authorized_transport(audio, replies, monkeypatch):
    factory = httpx.MockTransport(lambda req: replies.pop(0))
    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', lambda **kw: factory)
    with pytest.raises(RuntimeError, match='未开放'):
        await bcut.transcribe(audio, lambda:False, authorized=lambda:False)
    assert len(replies)==7
    assert (await bcut.transcribe(audio, lambda:False, authorized=lambda:True))[0]['text']=='样例'
    assert not replies


async def test_fail_closed_before_read(tmp_path):
    for transport in (None, object()):
        with pytest.raises(RuntimeError, match='未开放'):
            await bcut.transcribe(tmp_path / 'missing', lambda: False, transport=transport)


@pytest.mark.parametrize('limit', [0, 4])
async def test_invalid_size(audio, monkeypatch, limit):
    if not limit:
        audio.write_bytes(b'')
    else:
        monkeypatch.setattr(bcut, 'MAX_BYTES', limit)
    with pytest.raises(RuntimeError, match='转写失败'):
        await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(lambda _: pytest.fail()))


@pytest.mark.parametrize('after', range(8))
async def test_cancel_at_each_step(audio, replies, after):
    stop_at = len(replies) - after
    with pytest.raises(asyncio.CancelledError):
        await bcut.transcribe(audio, lambda: len(replies) <= stop_at,
                              transport=httpx.MockTransport(lambda _: replies.pop(0)))
    assert len(replies) == stop_at


@pytest.mark.parametrize('bad', [
    {'upload_urls': [BOSS + '/a', 'https://jssz-boss.biliapi.net.invalid/b']},
    {'upload_urls': [BOSS + '/a', 'https://test@jssz-boss.biliapi.net/b']},
    {'upload_urls': [BOSS + '/a', BOSS + ':443/b']},
    {'upload_urls': [BOSS + '/a', 'ftp://jssz-boss.biliapi.net/b']},
    {'size': 6}, {'per_size': 0}, {'per_size': 1}, {'per_size': bcut.MAX_PART + 1},
])
async def test_invalid_plan_before_first_put(audio, replies, bad):
    replies[0] = ok({**replies[0].json()['data'], **bad})
    with pytest.raises(RuntimeError, match='转写失败'):
        await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(lambda _: replies.pop(0)))
    assert len(replies) == 6


@pytest.mark.parametrize(('index', 'response'), [
    (0, httpx.Response(200, json={'code': 1, 'message': 'private'})),
    (1, httpx.Response(307, headers={'location': BOSS + '/private', 'etag': 'a'})),
    (2, httpx.Response(200)), (3, ok({'download_url': 'http://jssz-boss.biliapi.net/private'})),
    (4, httpx.Response(500, text='private')), (5, ok({'state': 3})),
    (6, ok({'state': 4, 'result': 'private'})),
    (6, ok({'state': 4, 'result': json.dumps({'utterances': [
        {'start_time': 5, 'end_time': 2, 'transcript': 'private'},
    ]})})),
])
async def test_error_stops_immediately(audio, replies, index, response):
    replies[index] = response
    with pytest.raises(RuntimeError, match='^在线语音转写失败$'):
        await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(lambda _: replies.pop(0)))
    assert len(replies) == 6 - index


@pytest.mark.parametrize('result', ['{"utterances": []}', {'utterances':None},
                                    {'utterances':[{'transcript':' '}]}, ''])
async def test_empty_material_is_not_protocol_failure(audio, replies, result):
    replies[6] = ok({'state':4, 'result':result})
    assert await bcut.transcribe(audio,lambda:False,transport=httpx.MockTransport(lambda _:replies.pop(0)))==[]


async def test_numeric_timestamps_and_placeholder():
    assert bcut._segments({'utterances':[{'transcript':''},
        {'start_time':'0','end_time':1200.0,'transcript':' 示例 '}]})==[{'start':0.,'end':1.2,'text':'示例'}]
    for bad in (True,-1,'nan',float('inf'),None,'100s'):
        with pytest.raises(bcut.OnlineFailure) as err:
            bcut._segments({'utterances':[{'start_time':bad,'end_time':2000,'transcript':'private'}]})
        assert '时间戳' in err.value.detail and 'private' not in err.value.detail


async def test_poll_refusal(audio,replies):
    replies[5]=httpx.Response(412,text='private')
    with pytest.raises(bcut.OnlineRefused) as err:
        await bcut.transcribe(audio,lambda:False,transport=httpx.MockTransport(lambda _:replies.pop(0)))
    assert err.value.detail=='查询识别结果：HTTP 412' and len(replies)==1


async def test_poll_limit(audio, replies, monkeypatch):
    monkeypatch.setattr(bcut, 'MAX_POLLS', 1)
    with pytest.raises(TimeoutError):
        await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(lambda _: replies.pop(0)))
    assert len(replies) == 1


@pytest.mark.parametrize('limit', ['TIMEOUT', 'REQUEST_TIMEOUT'])
async def test_timeout(audio, monkeypatch, limit):
    async def stalled(req):
        await asyncio.Event().wait()

    monkeypatch.setattr(bcut, limit, 0.01)
    with pytest.raises(TimeoutError, match='转写超时'):
        await bcut.transcribe(audio, lambda: False, transport=httpx.MockTransport(stalled))
