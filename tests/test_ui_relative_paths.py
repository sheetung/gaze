"""前端路径与网关模式断言。

面板同时挂在两种入口下：

* TCP 直连：``/``（页面里的相对路径直接落到 ``/api/...``）；
* fnOS 网关子路径：``/app/com-gaze/``（页面里的相对路径落到
  ``/app/com-gaze/api/...``，且网关只认带尾斜杠的 canonical 地址）。

因此页面里不能出现任何根绝对路径（``"/api/..."``、``"/assets/..."``、
``"/thumb..."``、``"/login"``），否则在子路径下必然 404。
网关模式下端口、登录口令都由 fnOS 管理，界面必须隐藏这些控件。
"""

import pathlib
import re
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
LOGIN = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")

# 页面自己请求的资源：必须相对，才能同时适配 / 与 /app/com-gaze/
OWN_ROOTS = ("api", "assets", "thumb", "cover", "login", "app")


def test_ui_has_no_root_absolute_own_urls():
    for name in OWN_ROOTS:
        pattern = re.compile(r"""["'`(]/""" + name + r"""\b""")
        hits = pattern.findall(UI)
        assert not hits, f"ui.html 仍存在根绝对路径 /{name}，子路径部署会 404"


def test_login_page_has_no_root_absolute_own_urls():
    for name in OWN_ROOTS:
        pattern = re.compile(r"""["'`(]/""" + name + r"""\b""")
        assert not pattern.findall(LOGIN), f"login.html 仍存在根绝对路径 /{name}"


def test_panel_api_calls_are_relative():
    # api() 的每个调用点都必须带 "./"，避免被解释成站点根
    calls = re.findall(r"""\bapi\(\s*["']([^"']+)["']""", UI)
    assert calls, "没有找到 api() 调用"
    bad = [c for c in calls if not c.startswith("./")]
    assert not bad, f"这些 api() 调用没有使用相对路径: {bad}"


def test_cover_and_assets_are_relative():
    assert 'src="./thumb?u=' in UI
    assert 'src="./assets/logo.svg"' in UI
    assert 'src="./assets/wechat.png"' in UI
    assert 'src="./assets/alipay.png"' in UI
    assert 'src="./assets/logo.png"' in LOGIN


def test_login_redirect_stays_inside_the_mount_point():
    # next 只接受站内单斜杠路径，并且必须仍在当前挂载点下
    assert "/^\\/(?![\\/\\\\])/.test(target)" in LOGIN
    assert "destination.pathname.startsWith(home.pathname)" in LOGIN
    assert 'fetch("./api/login"' in LOGIN


def test_logout_does_not_jump_to_site_root():
    assert 'location.href = new URL("./login", location.href).href' in UI
    assert 'location.href = "/login"' not in UI


def test_gateway_mode_hides_tcp_only_controls():
    assert "w.gateway_managed" in UI
    for element in ("tcpAuth", "tcpNetworkControls", "gatewayAuthDesc", "gatewayNetworkDesc"):
        assert f'id="{element}"' in UI, f"缺少网关模式需要的元素 {element}"
    # 网关模式下保存不能提交 web 区块（端口/口令由 fnOS 管理）
    assert re.search(r'if\(\$\("tcpAuth"\)\.hidden\)\s*\{\s*delete body\.web;', UI)


def test_gateway_mode_shows_mount_point_as_access_url():
    assert '$("lanUrls").textContent=new URL("./", location.href).href' in UI


def test_restart_redirect_keeps_the_mount_point():
    assert 'var base=new URL("./", location.href);' in UI
    assert 'location.href=dest.origin+base.pathname+"#settings"' in UI


def test_login_page_still_has_fixed_username_and_password_field():
    assert ">gaze<" in LOGIN or "gaze</b>" in LOGIN
    assert 'type="password"' in LOGIN