"""Bilibili web QR sign-in adapter. No public callback or client-supplied URL."""
from __future__ import annotations

import base64
import http.client
import io
import json
import re
from dataclasses import dataclass, replace
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from ..account_owner import AccountError, parse_uid
from ..config import BilibiliSettings
from .bilibili import BilibiliClient, BilibiliError, RISK_CODES, USER_AGENT

_HOST = 'passport.bilibili.com'
_BASE = '/x/passport-login/web/qrcode/'
_ERRORS = {
    'expired':'登录请求已过期或已取消，请重新开始',
    'invalid':'登录信息无效，请核对后重试',
    'changed':'登录信息或历史库已变化，请重新核对',
    'busy':'已有账号操作正在进行，请稍后再试',
    'managed':'登录信息由部署环境管理，请在部署配置中修改',
    'network':'暂时无法连接 B 站，原账号未更换，请稍后重试',
    'risk':'B 站暂时限制访问，已停止请求，请稍后再试',
    'qr':'暂时无法使用扫码登录，请使用手动配置',
    'qr_link':'扫码地址未通过安全校验，请更新观己或改用手动配置',
    'qr_image':'无法在本机绘制二维码，请检查安装包或改用手动配置',
    'history':'无法确认观看历史读取权限，未保存登录',
}


class LoginError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_ERRORS[reason])


@dataclass(frozen=True, repr=False)
class Candidate:
    uid: int
    name: str
    session: BilibiliSettings


def qr_available():
    try:
        import segno  # noqa: F401
        return True
    except ImportError:
        return False


def _passport(key=None):
    # Fixed TLS origin, no redirects, no HTTP debug logging of the poll URL.
    path = _BASE + ('generate' if key is None else 'poll?' + urlencode({'qrcode_key':key}))
    conn = http.client.HTTPSConnection(_HOST, timeout=10)
    try:
        conn.request('GET', path, headers={'User-Agent':USER_AGENT, 'Accept':'application/json',
                                           'Referer':'https://www.bilibili.com/'})
        response = conn.getresponse()
        if response.status in (403,412,429):
            raise LoginError('risk')
        if response.status != 200:
            raise LoginError('qr')
        raw_body = response.read(65537)
        if len(raw_body)>65536:
            raise LoginError('qr')
        payload = json.loads(raw_body)
        if not isinstance(payload,dict) or type(payload.get('code')) is not int:
            raise LoginError('qr')
        if payload['code'] in RISK_CODES:
            raise LoginError('risk')
        if payload['code'] != 0 or not isinstance(payload.get('data'),dict):
            raise LoginError('qr')
        cookies = SimpleCookie()
        for raw in response.headers.get_all('Set-Cookie',[]):
            cookies.load(raw)
        return payload['data'], {name:item.value for name,item in cookies.items()}
    except LoginError:
        raise
    except (OSError,http.client.HTTPException):
        raise LoginError('network') from None
    except Exception:
        raise LoginError('qr') from None
    finally:
        conn.close()


def start_qr():
    if not qr_available():
        raise LoginError('qr_image')
    import segno
    data,_ = _passport()
    key, url = data.get('qrcode_key'), data.get('url')
    if (not isinstance(key,str) or not re.fullmatch('[a-zA-Z0-9_-]{8,256}',key)
            or not isinstance(url,str) or len(url)>2048 or not url.isascii() or not url.isprintable()):
        raise LoginError('qr_link')
    try:
        target = urlsplit(url)
        fields = parse_qs(target.query,keep_blank_values=True,max_num_fields=12)
    except ValueError:
        raise LoginError('qr_link') from None
    # Issuance remains on passport; the new mobile landing page is on account.
    legacy = target.netloc==_HOST and target.path in ('/h5-app/passport/login/scan','/qrcode/h5/login')
    mobile = (target.netloc=='account.bilibili.com' and target.path=='/h5/account-h5/auth/scan-web'
              and set(fields)<={'navhide','callback','qrcode_key','from'} and fields.get('callback')==['close']
              and fields.get('from',[''])==[''] and fields.get('navhide') in (['0'],['1']))
    if (not url.startswith('https://') or target.fragment or not (legacy or mobile)
            or fields.get('qrcode_key')!=[key] or fields.get('callback',['close'])!=['close']):
        raise LoginError('qr_link')
    stream=io.BytesIO()
    try:
        segno.make_qr(url,error='m').save(stream,kind='svg',scale=5,border=4,light='white',xmldecl=False)
    except Exception:
        raise LoginError('qr_image') from None
    return key,base64.b64encode(stream.getvalue()).decode('ascii')


def _field(value, *, required=False):
    if not isinstance(value,str) or not re.fullmatch(r'[\x21-\x7e]{0,4096}',value) or ';' in value:
        raise LoginError('invalid')
    if required and not value:
        raise LoginError('invalid')
    return value


def manual(settings, body):
    return replace(settings,sessdata=_field(body.get('sessdata'),required=True),
                   bili_jct=_field(body.get('bili_jct','')),buvid3='')


def poll_qr(key,settings):
    data,cookies = _passport(key)
    code = data.get('code')
    if type(code) is not int:
        raise LoginError('qr')
    if code in (86101,86090):
        return ('waiting' if code==86101 else 'scanned'),None
    if code==86038:
        raise LoginError('expired')
    if code!=0:
        raise LoginError('qr')
    # Only use the cookies issued by this response. Never visit or expose
    # redirects, refresh material or third-party URLs from the payload.
    return 'confirmed',replace(settings,sessdata=_field(cookies.get('SESSDATA'),required=True),
                               bili_jct=_field(cookies.get('bili_jct','')),buvid3=_field(cookies.get('buvid3','')))


async def _inspect(settings, expected, *, identity_only=False):
    if not settings.has_login:
        raise AccountError('missing')
    _field(settings.sessdata,required=True)
    _field(settings.bili_jct)
    _field(settings.buvid3)
    opts=replace(settings,max_retries=1,risk_policy='stop',timeout=10,request_interval=1.2,request_jitter=0)
    client=BilibiliClient(opts)
    try:
        async with httpx.AsyncClient(headers=client._headers(),timeout=10,follow_redirects=False,
                                     trust_env=False) as http:
            async with BilibiliClient(opts,client=http) as bili:
                info=await bili.check_login()
                if info.get('logged_in') is not True:
                    raise AccountError('expired')
                uid=parse_uid(info.get('mid'))
                if expected and uid!=expected:
                    raise AccountError('mismatch')
                name=info.get('uname')
                if not isinstance(name,str) or not name.strip() or len(name)>128 or not name.isprintable():
                    raise AccountError()
                if not identity_only and not await bili.check_history_access():
                    raise LoginError('history')
                return Candidate(uid,name,settings)
    except BilibiliError as exc:
        if exc.risk:
            raise LoginError('risk') from None
        if exc.code==-101:
            raise AccountError('expired') from None
        raise LoginError('history' if exc.code else 'network') from None
    except httpx.HTTPError:
        raise LoginError('network') from None


async def previous_uid(settings):
    try:
        return (await _inspect(settings,None,identity_only=True)).uid
    except AccountError as exc:
        if exc.reason=='expired':
            return None
        raise


async def verify(settings, expected):
    return await _inspect(settings,expected)
