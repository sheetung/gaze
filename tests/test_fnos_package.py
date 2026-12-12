"""Native package contract; no staging, network or packaging required."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / 'fnos/fnos-app'
PROBE = PKG / 'app/gatewaycheck.py'


def test_gateway_is_only_desktop_entry():
    manifest = dict(line.split('=', 1) for line in (PKG/'manifest').read_text('utf-8').splitlines() if line)
    assert manifest['install_dep_apps'] == 'python312'
    assert manifest['os_min_version'] == '1.2.1200'
    assert 'service_port' not in manifest
    entries = json.loads((PKG/'app/ui/config').read_text('utf-8'))['.url']
    assert list(entries) == [manifest['desktop_applaunchname']]
    entry = entries[manifest['desktop_applaunchname']]
    assert entry['gatewayPrefix'] == '/app/' + manifest['appname'].replace('.', '-')
    assert entry['url'] == entry['gatewayPrefix'] + '/'
    assert entry['gatewayPrefix'] + '/healthz' in (PKG/'cmd/main').read_text('utf-8')
    assert entry['gatewaySocket'] == 'app.sock' and 'port' not in entry
    assert entry['allUsers'] is False and entry['control']['accessPerm'] == 'editable'
    wizard = json.loads((PKG/'wizard/install').read_text('utf-8'))
    assert all(item['type'] == 'tips' for step in wizard for item in step['items'])
    main = (PKG/'cmd/main').read_text('utf-8')
    assert 'export GAZE_GATEWAY_SOCKET="$TRIM_APPDEST/app.sock"' in main
    assert all(key not in main for key in ('GAZE_PORT', 'GAZE_ALLOW_LAN', '--port', '--host', 'port.conf'))


@pytest.mark.skipif(not hasattr(socket, 'AF_UNIX'), reason='OS lacks AF_UNIX')
@pytest.mark.parametrize('code,body,expected', [(200, b'{"ok":true}', 0), (200, b'{"ok":false}', 1), (403, b'{"ok":true}', 1)])
def test_health_probe_checks_http_and_json(code, body, expected):
    with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
        path = os.path.join(tmp, 'app.sock')
        listener.bind(path)
        listener.listen(2)
        listener.settimeout(3)
        requests = []

        def reply():
            with listener.accept()[0] as client:
                requests.append(client.recv(4096))
                client.sendall(f'HTTP/1.0 {code} Test\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)

        thread = threading.Thread(target=reply)
        thread.start()
        try:
            result = subprocess.run([sys.executable, str(PROBE), path, '/app/com-gaze/healthz', '0.15'], timeout=5)
        finally:
            thread.join(4)
            listener.close()
            if os.path.exists(path):
                os.unlink(path)
        assert requests and requests[0].startswith(b'GET /app/com-gaze/healthz ')
        assert result.returncode == expected


def test_developer_link_points_to_the_product_homepage():
    """应用中心「开发者」里的链接要能点开，指向产品主页而不是仓库根。"""
    fields = {}
    for line in (PKG / "manifest").read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            fields[key.strip()] = value.strip()
    assert fields["maintainer"] == "sheetung"
    assert fields["maintainer_url"] == "https://sheetung.github.io/gaze/"
    assert fields["distributor_url"] == "https://github.com/sheetung/gaze"
