"""Offline tests of sign-in provider. No browser sessions or live account requests."""
import asyncio
import base64
from email.message import Message
import json
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import httpx
import pytest

from gaze.account_owner import AccountError
from gaze.config import BilibiliSettings
from gaze.fetch import account as provider
from gaze.fetch.bilibili import API_NAV, API_HISTORY_CURSOR, BilibiliClient


@pytest.fixture
def settings():
    return BilibiliSettings('local-test','', '',0,0,1,1,1,'stop')


@pytest.fixture
def passport(monkeypatch):
    replies=[]
    class Fake:
        def __init__(self,host,timeout):
            assert host=='passport.bilibili.com' and timeout>0
        def request(self,method,path,headers):
            assert method=='GET' and 'Cookie' not in headers
            assert path.startswith('/x/passport-login/web/qrcode/')
        def getresponse(self):
            self.status,payload,cookies=replies.pop(0)
            self.raw=json.dumps(payload).encode()
            self.headers=Message()
            for cookie in cookies:
                self.headers['Set-Cookie']=cookie
            return self
        def read(self,n):return self.raw[:n]
        def close(self):pass
    monkeypatch.setattr(provider.http.client,'HTTPSConnection',Fake)
    return replies


@pytest.mark.parametrize('prefix', ['https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=',
    'https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&callback=close&qrcode_key='])
def test_local_qr_and_state_machine(passport,settings,prefix):
    pytest.importorskip('segno')
    key='fixture-only-123'
    url=prefix+key+('&from=' if 'account.bilibili.com' in prefix else '')
    passport.append((200,{'code':0,'data':dict(qrcode_key=key,url=url)},[]))
    actual,picture=provider.start_qr()
    assert actual==key and ElementTree.fromstring(base64.b64decode(picture)).tag.endswith('svg')
    for code,expected in [(86101,'waiting'),(86090,'scanned')]:
        passport.append((200,{'code':0,'data':dict(code=code)},[]))
        assert provider.poll_qr(key,settings)==(expected,None)
    passport.append((200,{'code':0,'data':dict(code=0,url='https://example.invalid/',refresh_token='unused')},
                     ['SESSDATA=mock-session; Secure; HttpOnly','bili_jct=mock-csrf; Secure']))
    state,candidate=provider.poll_qr(key,settings)
    assert state=='confirmed' and candidate.sessdata=='mock-session' and candidate.bili_jct=='mock-csrf'
    assert 'mock-session' not in repr(candidate) and settings.sessdata=='local-test'


@pytest.mark.parametrize('url',['https://example.invalid/login','https://passport.bilibili.com/other',
    'http://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=fixture-only',
    'https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=wrong'])
def test_refuse_unexpected_qr_origin(passport,url):
    pytest.importorskip('segno')
    passport.append((200,{'code':0,'data':dict(qrcode_key='fixture-only',url=url)},[]))
    with pytest.raises(provider.LoginError):provider.start_qr()


@pytest.mark.parametrize('change',['callback=other','qrcode_key=wrong','navhide=1&callback=close','next=external','from=external'])
def test_new_scan_link_rejects_changed_target(passport,change):
    pytest.importorskip('segno')
    key='a'*32
    url='https://account.bilibili.com/h5/account-h5/auth/scan-web?callback=close&navhide=1&qrcode_key='+key+'&'+change
    passport.append((200,{'code':0,'data':dict(qrcode_key=key,url=url)},[]))
    with pytest.raises(provider.LoginError,match='扫码地址未通过'):provider.start_qr()


@pytest.mark.parametrize('status,code,reason',[(302,0,'qr'),(403,0,'risk'),(429,0,'risk'),(200,86038,'expired'),(200,999,'qr'),(200,0,'invalid')])
def test_rejected_qr(passport,settings,status,code,reason):
    passport.append((status,{'code':0,'data':dict(code=code,message='not-for-panel')},[]))
    with pytest.raises(provider.LoginError) as err:provider.poll_qr('example',settings)
    assert err.value.reason==reason and 'not-for-panel' not in str(err.value)


@pytest.mark.parametrize('bad',['', 'x; other=test', 'x\nInjected: 1', 'x'*4097, None,{},True])
def test_reject_bad_manual(settings,bad):
    with pytest.raises(provider.LoginError):provider.manual(settings,dict(sessdata=bad))


@pytest.mark.parametrize('scenario',['success','mismatch','no_history','risk','invalid','malformed','offline'])
def test_verify_uses_auth_and_history_separately(settings,scenario,monkeypatch):
    calls=[]
    def respond(request):
        assert request.url.host=='api.bilibili.com'
        calls.append(request.url.path)
        if request.url.path==httpx.URL(API_NAV).path:
            return httpx.Response(200,json={'code':0,'data':{'isLogin':'false' if scenario=='malformed' else scenario!='invalid','mid':42,'uname':'示例'}})
        assert request.url.path==httpx.URL(API_HISTORY_CURSOR).path
        if scenario=='offline':raise httpx.ConnectError('private message')
        if scenario=='risk':return httpx.Response(412)
        return httpx.Response(200,json={'code':0,'data':{} if scenario=='no_history' else {'list':[]}})
    client=httpx.AsyncClient
    monkeypatch.setattr(provider.httpx,'AsyncClient',lambda **kw:client(**kw,transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(BilibiliClient,'_get_mixin_key',AsyncMock(return_value='0'*32))
    from gaze.fetch import bilibili
    monkeypatch.setattr(bilibili.RateLimiter,'wait',AsyncMock())
    monkeypatch.setattr(bilibili.asyncio,'sleep',AsyncMock())
    if scenario=='success':
        result=asyncio.run(provider.verify(settings,42))
        assert result.uid==42 and result.name=='示例' and len(calls)==2
    else:
        with pytest.raises((AccountError,provider.LoginError)) as err:
            asyncio.run(provider.verify(settings,43 if scenario=='mismatch' else 42))
        assert 'private message' not in str(err.value)
        expected={'mismatch':'mismatch','invalid':'expired','malformed':'network','risk':'risk','offline':'network','no_history':'history'}
        assert err.value.reason==expected[scenario]
        assert len(calls)==(1 if scenario in ('invalid','malformed','mismatch') else 2)
