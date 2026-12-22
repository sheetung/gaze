"""No real downloads, accounts, network endpoints or inference engines."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from gaze.asr import bcut, local, preferences, runtime
from gaze.asr.pipeline import SpeechBatch, checked
from gaze.core.media import AnalysisRequest, MediaIdentity, ProviderStop
from gaze.providers import bilibili
from gaze.store import Store
from gaze.transcript.pipeline import Transcript
from test_web_backup_api import ADMIN, PREFIX, READER, Fake, cfg


def selection(online=False, local=True):
    return dict(version=preferences.VERSION, accepted=True, online=online, local=local, model='tiny')


def test_device_consent(cfg, monkeypatch):
    from gaze.web import app
    from gaze import backup
    path = PREFIX + '/api/asr/'
    def get():
        return Fake('GET', path+'status', headers=ADMIN).run(gateway=True).response[1]
    def post(route, body, headers=ADMIN):
        return Fake('POST', path+route, body, headers).run(gateway=True).response[0]
    (cfg.parent/'gateway-users').write_text('reader\n')
    assert not get()['local'] and not get()['accepted'] and not get()['granted']
    assert post('prepare', {}) == 400
    assert post('settings', selection(), READER) == 403
    assert post('settings', selection(online=True)) == 400
    assert post('settings', selection() | {'version':'old'}) == 400
    assert post('settings', selection() | {'local':'true'}) == 400
    assert post('settings', selection() | {'accepted':False}) == 400
    assert post('settings', selection()) == 200
    assert get()['accepted'] and get()['local'] and not get()['ready']
    conf = app._load_cfg()
    _, archive = backup.inspect(backup.create(conf, app._read_raw_config(), 'all'))
    assert not any('consent' in key or '.asr' in key for key in archive.files)
    assert post('prepare', {'url':'no'}) == 400
    assert post('settings', selection(local=False) | {'accepted':False}) == 200
    assert not get()['accepted'] and not get()['local']
    monkeypatch.setattr(app, '_panel_token', lambda:'')
    assert Fake('POST','/api/asr/settings',selection()).run().response[0] == 403


ROWS = [{'start': 0., 'end': 58., 'text':'单张显卡推理速度和内存带宽测试。' * 8}]


@pytest.mark.asyncio
@pytest.mark.parametrize('network,cpu,fail,expected', [
    (False,False,False,[]), (True,False,False,['get','online','clean']),
    (False,True,False,['get','local','clean']), (True,True,False,['get','online','clean']),
    (True,True,True,['get','online','local','clean']), (True,False,True,['get','online','clean'])])
async def test_switches(tmp_path, monkeypatch, network, cpu, fail, expected):
    monkeypatch.setattr(preferences,'ONLINE_AVAILABLE',True)
    monkeypatch.setattr(runtime,'ready',lambda *_:True)
    monkeypatch.setattr(runtime,'audio_ready',lambda *_:True)
    preferences.save(tmp_path,selection(network,cpu) | {'recipient':preferences.RECIPIENT if network else ''})
    events=[]
    @asynccontextmanager
    async def acquire(stop):
        events.append('get')
        try: yield tmp_path / 'audio'
        finally: events.append('clean')
    async def online(path,stop,*,authorized,progress):
        assert authorized()
        progress('在线识别中 · 已等待 10 秒')
        events.append('online')
        return [{'start':0,'end':700,'text':'wrong'}] if fail else ROWS
    async def offline(path,model,stop,*,duration,progress):
        assert path == tmp_path / 'audio' and model == tmp_path / 'tiny'
        assert duration == 60
        progress('本地 CPU 转写 · 00:30 / 01:00 · 50%')
        events.append('local')
        return ROWS
    monkeypatch.setattr(local,'transcribe',offline)
    monkeypatch.setattr(bcut,'transcribe',online)
    logs=[]
    batch=SpeechBatch(tmp_path,lambda:False,lambda *args:logs.append(args[0]))
    result=await batch.obtain('one',60,acquire,lambda:None)
    assert events==expected and bool(result)==(cpu or (network and not fail))
    if network:
        assert any('已等待' in line for line in logs)
    if fail:
        assert any('时间轴超出' in line for line in logs)
    if 'local' in events:
        assert any('50%' in line for line in logs)
    assert any('完成 · 100%' in line for line in logs)==bool(result)
    assert 'wrong' not in str(logs) and ROWS[0]['text'] not in str(logs)
    await batch.obtain('one',60,acquire,lambda:result)
    assert events==expected


@pytest.mark.asyncio
async def test_export_failure_and_fallback_progress(tmp_path,monkeypatch):
    from gaze.web.diagnostics import Journal
    journal = Journal(tmp_path)
    run = journal.start(SimpleNamespace(timezone='UTC'), ['2026-01-01'], 'manual', '')
    def log(msg,stage,level='INFO'):
        journal.append(run,level,msg,f'[{stage}] {msg}')
    monkeypatch.setattr(runtime,'ready',lambda *_:True)
    monkeypatch.setattr(runtime,'audio_ready',lambda *_:True)
    preferences.save(tmp_path, selection(True,True) | {'recipient':preferences.RECIPIENT})
    @asynccontextmanager
    async def acquire(stop):
        yield tmp_path / 'private-audio'
    async def online(*args,**kwargs):
        raise bcut.OnlineFailure('校验合并资源地址','格式不符或未通过安全校验')
    async def cpu(*args,progress,**kwargs):
        progress('本地 CPU 转写 · 00:30 / 01:00 · 50%')
        return ROWS
    monkeypatch.setattr(bcut,'transcribe',online)
    monkeypatch.setattr(local,'transcribe',cpu)
    await SpeechBatch(tmp_path,lambda:False,log).obtain('test',60,acquire,lambda:None)
    report=journal.export(str(run))
    assert '在线转写失败  1 条' in report and '校验合并资源地址' in report
    assert '50%' in report and '本地转写完成 · 100%' in report
    assert 'private-audio' not in report and ROWS[0]['text'] not in report


def test_audio_only_no_model_download(tmp_path, monkeypatch):
    installed=[]
    def install(path, check):
        check()
        path.mkdir()
        installed.append(path.name)
    monkeypatch.setattr(runtime, '_install', install)
    monkeypatch.setattr(runtime, '_download', lambda *_:pytest.fail('unexpected model download'))
    runtime.prepare(tmp_path, 'audio', lambda:False)
    assert installed==['extractor'] and (tmp_path/'extractor').is_dir()


def test_combined_save_and_revoke(cfg, monkeypatch):
    from gaze.web import app
    monkeypatch.setattr(runtime, 'audio_ready', lambda *_:True)
    def save(opts):
        return Fake('POST', PREFIX+'/api/config', {'speech':opts}, ADMIN).run(gateway=True).response
    root=app._load_cfg().data_dir/'.asr'
    root.mkdir(parents=True)
    (root/'consent.json').write_text('{"version":"1.0","accepted":true,"model":"tiny","revision":1,"online":true}')
    assert preferences.read(root).accepted and not preferences.read(root).online
    assert save(selection(True,False))[0]==400
    code,data=save(selection(True,False)|{'recipient':preferences.RECIPIENT})
    assert code==200 and data['speech']['online'] and not data['speech']['local']
    assert 'speech' not in app._read_raw_config()
    assert save(selection(False,False)|{'recipient':''})[0]==200
    assert not preferences.read(root).online and not preferences.read(root).granted
    assert save(selection(True,True))[0]==400


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',[ProviderStop,asyncio.CancelledError,TimeoutError])
async def test_stop_before_recognition(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(runtime,'ready',lambda *_:True)
    preferences.save(tmp_path,selection())
    @asynccontextmanager
    async def acquire(stop):
        raise failure('private')
        yield
    messages=[]
    batch=SpeechBatch(tmp_path,lambda:False,lambda *a:messages.append(str(a)))
    task=batch.obtain('test',120,acquire,lambda:None)
    if failure == TimeoutError:
        assert await task is None
    else:
        with pytest.raises(failure):await task
    assert 'private' not in str(messages)


@pytest.mark.asyncio
async def test_provider_integration_and_cache(tmp_path,monkeypatch):
    calls=[]
    root=tmp_path/'.asr'
    preferences.save(root,selection())
    monkeypatch.setattr(runtime,'ready',lambda *_:True)
    @asynccontextmanager
    async def acquire(key,duration,work,stop):
        calls.append('audio')
        yield work / 'audio'
    async def decode(*args, **kwargs):
        calls.append('cpu')
        return ROWS
    async def missing(*a,**kw):return Transcript('BV0000000000','none','')
    monkeypatch.setattr(bilibili,'audio_file',acquire)
    monkeypatch.setattr(local,'transcribe',decode)
    request=AnalysisRequest(MediaIdentity('bilibili','BV0000000000'))
    with Store(tmp_path/'db') as db:
        db.save_video_meta(request.media,dict(title='demo',duration=60))
        provider=bilibili.BilibiliProvider(None,db,SimpleNamespace(obtain=missing,
            config=SimpleNamespace(prefer_sources=['asr']),asr=SimpleNamespace(max_duration_sec=5400)),
            SimpleNamespace(available=False),None,tmp_path,lambda *a:None,
            speech=SpeechBatch(root,lambda:False,lambda *a:None))
        first=await provider.prepare(request)
        assert first.transcript.source=='asr-local'
        assert (await provider.prepare(request)).transcript.text==first.transcript.text
        db.save_transcript(request.media,source='cc',language='zh',text='原字幕'*55)
        assert (await provider.prepare(request)).transcript.source=='cc'
        assert calls==['audio','cpu'] and db.dates_with_events()==[]


@pytest.mark.asyncio
async def test_empty_inputs_do_not_disable_service_but_412_does(tmp_path,monkeypatch):
    monkeypatch.setattr(runtime,'audio_ready',lambda *_:True)
    preferences.save(tmp_path, selection(True,False)|{'recipient':preferences.RECIPIENT})
    attempts=[]
    @asynccontextmanager
    async def acquire(stop):
        attempts.append('audio')
        yield tmp_path/'sample'
    async def online(*args,**kwargs):
        if len(attempts)<=2:return []
        if len(attempts)==3:return ROWS
        raise bcut.OnlineRefused('查询识别结果','HTTP 412')
    monkeypatch.setattr(bcut,'transcribe',online)
    batch=SpeechBatch(tmp_path,lambda:False,lambda *args:None)
    results=[await batch.obtain(i,60,acquire,lambda:None) for i in range(5)]
    assert list(map(bool,results))==[False,False,True,False,False] and len(attempts)==4


def test_short_clip_language_and_repetition():
    row = dict(start=0, end=16, text='A short example explaining how it works.', language='en')
    result = checked([row],18,'asr-local')
    assert result.usable and result.language=='en' and 'language' not in result.segments[0]
    assert checked([row],180,'asr-local') is None
    assert checked([dict(row, text='aa bb cc !! ?， '*12)],47,'asr-local') is None
    assert checked([dict(row,language='not a language')],18,'asr-local').language==''
    assert checked([dict(row,language=None)],18,'asr-bcut').language==''
    data=bcut._segments({'language':'ja','utterances':[dict(start_time=0,end_time=16000,transcript=row['text'])]})
    assert checked(data,18,'asr-bcut').language=='ja'


def test_invalid_asr_materials():
    for rows in ([],ROWS*10,[{'start':5,'end':4,'text':'word'*100}],
                 [{'start':0,'end':400,'text':'wrong-track'*20}]):
        assert checked(rows,60,'asr-local') is None
