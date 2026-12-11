"""Trusted Unix transport, prefixed HTTP routes, and safe socket lifecycle."""
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
from email.message import Message
from types import SimpleNamespace

import pytest

from gaze.web import app

PREFIX = '/app/com-gaze'
ADMIN = {'X-Trim-Userid': '1000', 'X-Trim-Isadmin': 'true'}


class Request(app.Handler):
    def __init__(self, path, headers=(), *, gateway=True):
        self.path = path
        self.server = SimpleNamespace(gateway_mode=gateway)
        self.headers = Message()
        for name, value in dict(headers).items():
            self.headers[name] = value

    def _json(self, data, code=200):
        self.response = code, data

    def _redirect(self, location):
        self.response = 302, location


@pytest.mark.parametrize('method,path', [('GET', '/'), ('GET', '/login'), ('GET', '/api/report'),
                                        ('GET', '/thumb'), ('GET', '/assets/logo.png'),
                                        ('POST', '/api/logout'), ('POST', '/api/config')])
def test_data_requires_gateway_admin(method, path):
    for headers, expected in [({'X-Trim-Isadmin': 'true'}, 401),
                              ({'X-Trim-Userid': '1', 'X-Trim-Isadmin': 'false'}, 403)]:
        request = Request(PREFIX + path, headers)
        getattr(request, 'do_' + method)()
        assert request.response[0] == expected


@pytest.mark.parametrize('key,value', [('X-Trim-Isadmin', 'false'), ('X-Trim-Userid', '2')])
def test_duplicate_identity_rejected(key, value):
    request = Request(PREFIX + '/api/job', ADMIN)
    request.headers[key] = value
    request.do_GET()
    assert request.response[0] in (401, 403)


def test_authorized_regular_account_can_open_and_use_api(monkeypatch, tmp_path):
    monkeypatch.setenv('GAZE_CONFIG_PATH', str(tmp_path / 'config.toml'))
    allowed = tmp_path / 'gateway-users'
    headers = {'X-Trim-Userid': '1001', 'X-Trim-Isadmin': 'false', 'X-Trim-Username': 'reader'}
    for names, expected in [(None, 403), ('reader2\n', 403), ('reader\n', 200), ('', 403)]:
        if names is not None:
            allowed.write_text(names, encoding='utf-8')
        req = Request(PREFIX + '/api/job', headers)
        req.do_GET()
        assert req.response[0] == expected
    allowed.write_text('reader\n', encoding='utf-8')
    req = Request(PREFIX, headers)
    req.do_GET()
    assert req.response == (302, PREFIX + '/')
    req = Request(PREFIX + '/api/job', headers)
    req.headers['X-Trim-Username'] = 'other'
    req.do_GET()
    assert req.response[0] == 403


def test_entry_health_and_transport_boundary(monkeypatch):
    monkeypatch.setattr(app, '_panel_authorized', lambda headers: False)
    for path in (PREFIX, PREFIX + '/login'):
        request = Request(path, ADMIN)
        request.do_GET()
        assert request.response == (302, PREFIX + '/')
    for path in ('/healthz', PREFIX + '/healthz'):
        request = Request(path)
        request.do_GET()
        assert request.response == (200, {'ok': True})
    for path, gateway, expected in [('/api/job', False, 401), ('/api/job', True, 404),
                                    (PREFIX + 'other/api/job', True, 404),
                                    (PREFIX + '/api/job', True, 200)]:
        request = Request(path, ADMIN, gateway=gateway)
        request.do_GET()
        assert request.response[0] == expected


@pytest.mark.parametrize('invalid', ['', 'relative/app.sock'])
def test_invalid_socket_env_never_falls_back_to_tcp(monkeypatch, invalid):
    monkeypatch.setenv('GAZE_GATEWAY_SOCKET', invalid)
    monkeypatch.setattr(app, 'ThreadingHTTPServer', lambda *a: pytest.fail('unexpected TCP listener'))
    with pytest.raises(SystemExit, match='GAZE_GATEWAY_SOCKET'):
        app.serve()


@pytest.mark.skipif(app._GATEWAY_SERVER_CLASS is None, reason='requires Unix account groups')
@pytest.mark.parametrize('mode,owner,group,groups,allowed', [
    (0o775, 965, 961, [901, 961], True),
    (0o775, 965, 901, [901, 961], False),
    (0o775, 965, 961, [901], False),
    (0o777, 965, 961, [901, 961], False),
    (0o775, 999, 961, [901, 961], False),
    (0o755, 0, 901, [901, 961], True),
])
def test_fnos_gateway_directory_permissions(monkeypatch, mode, owner, group, groups, allowed):
    import grp
    import pwd

    monkeypatch.setattr(os, 'geteuid', lambda: 965)
    monkeypatch.setattr(os, 'getegid', lambda: 901)
    monkeypatch.setattr(os, 'getgroups', lambda: groups)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_name='gaze'))
    monkeypatch.setattr(grp, 'getgrnam', lambda name: SimpleNamespace(gr_gid=961))
    parent = SimpleNamespace(st_mode=mode, st_uid=owner, st_gid=group)
    if allowed:
        app._check_gateway_directory(parent)
    else:
        with pytest.raises(SystemExit, match='网关 socket 目录权限不受信任'):
            app._check_gateway_directory(parent)


def _get(path, route, headers):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(str(path))
        conn = http.client.HTTPConnection('localhost')
        conn.sock = sock
        conn.request('GET', route, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()


@pytest.mark.skipif(app._GATEWAY_SERVER_CLASS is None, reason='requires Unix socket server')
def test_socket_lifecycle_and_requests():
    # Keep the path below sockaddr_un.sun_path even on long CI checkout paths.
    with tempfile.TemporaryDirectory(dir='/tmp') as run:
        path = Path(run) / 'app.sock'
        env = {**os.environ, 'GAZE_GATEWAY_SOCKET': str(path), 'GAZE_CONFIG_PATH': str(Path(run)/'config.toml')}
        command = [sys.executable, '-m', 'gaze.cli', '--data-dir', run, 'serve']
        def start():
            return subprocess.Popen(command, env=env)
        path.write_text('keep')
        with start() as refused:
            assert refused.wait(8) != 0
        assert path.read_text() == 'keep'
        path.unlink()
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(path))
        for _ in range(2):
            proc = start()
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        status, data = _get(path, PREFIX + '/healthz', {})
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        assert proc.poll() is None and time.monotonic() < deadline
                        time.sleep(.05)
                assert status == 200 and json.loads(data) == {'ok': True}
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
                with start() as duplicate:
                    assert duplicate.wait(8) != 0
                assert _get(path, PREFIX + '/api/state', {})[0] == 401
                status, data = _get(path, PREFIX + '/api/state', ADMIN)
                assert status == 200 and json.loads(data)['config']['web']['gateway_managed']
            finally:
                proc.terminate()
                proc.wait(8)
            assert not path.exists()
