"""Login and account changes are two separate operations. No network calls."""
from dataclasses import replace
import json

import pytest

from gaze import account_owner as owner
from gaze.fetch import account
from gaze.web import app, routes_account as routes
from test_web_backup_api import ADMIN, READER, PREFIX, Fake, cfg


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    routes._clear()
    async def verify(settings,expected):
        uid = 42 if settings.sessdata=='demo-A' else 43
        if expected is not None and expected!=uid:
            raise owner.AccountError('mismatch')
        return account.Candidate(uid,'示例',settings)
    async def previous(settings):
        return (await verify(settings,None)).uid
    monkeypatch.setattr(account,'verify',verify)
    monkeypatch.setattr(account,'previous_uid',previous)
    monkeypatch.setattr(account,'start_qr',lambda: ('fixture-ticket','encoded-image'))
    monkeypatch.setattr(account,'poll_qr',lambda key,cfg: ('confirmed', replace(cfg,sessdata='demo-A')))
    yield
    routes._clear()


def action(op,body=None,actor=None):
    path=('/api/account/'+op)
    h=Fake('GET' if op=='status' else 'POST', (PREFIX if actor else '')+path,body,actor)
    return h.run(bool(actor)).response


def start(session='demo-A',actor=None):
    return action('start',dict(method='manual',sessdata=session),actor)


def confirm(ticket, uid='42',actor=None):
    return action('confirm',dict(token=ticket['token'],uid=uid),actor)


def test_legacy_confirmation_logout_and_wrong_account(cfg):
    before=cfg.read_bytes()
    assert action('status')[1]['legacy']
    code,preview=start()
    assert code==200 and preview['uid']=='42' and preview['state']=='confirm' and preview['legacy']
    assert preview['require_uid'] is True
    assert 'demo-A' not in json.dumps(preview) and before==cfg.read_bytes()
    assert confirm(preview,'43')[0]==400 and before==cfg.read_bytes()
    assert confirm(preview)[0]==200 and confirm(preview)[0]==400
    assert app._load_cfg().bilibili.account_uid=='42'
    assert action('status')[1]['owner_uid']=='42'
    saved=cfg.read_bytes()
    assert start('demo-B')[0]==400 and cfg.read_bytes()==saved
    assert action('logout',{})[0]==200
    assert not app._load_cfg().bilibili.has_login and action('status')[1]['owner_uid']=='42'
    assert start('demo-B')[0]==400
    assert confirm(start()[1])[0]==200
    with app.Store(app._load_cfg().db_path) as store:
        assert owner.owner(store)==42 and len(store.events_for_date('2026-12-01'))==1


def test_do_not_claim_old_account_with_another_uid(cfg):
    raw=app._read_raw_config();raw['bilibili']={'sessdata':'demo-A'};app._write_config(raw)
    before=cfg.read_bytes()
    assert start('demo-B')[0]==400 and cfg.read_bytes()==before
    current=action('start',{'method':'current'})[1]
    assert current['uid']=='42' and current['legacy'] and not current['require_uid']
    assert cfg.read_bytes()==before and not action('status')[1]['owner_uid']
    assert confirm(current)[0]==200


def test_legacy_replacement_requires_input_only_without_valid_reference(cfg,monkeypatch):
    raw=app._read_raw_config();raw['bilibili']={'sessdata':'demo-A'};app._write_config(raw)
    assert start()[1]['require_uid'] is False
    async def expired(settings):return None
    monkeypatch.setattr(account,'previous_uid',expired)
    assert start()[1]['require_uid'] is True


def test_permissions_and_settings_bypass(cfg,monkeypatch):
    (cfg.parent/'gateway-users').write_text('reader\n')
    assert not action('status',actor=READER)[1]['admin']
    assert start(actor=READER)[0]==403 and action('logout',{},READER)[0]==403
    before=cfg.read_bytes()
    for k in ['sessdata','bili_jct','buvid3','account_uid','refresh_token']:
        assert Fake('POST','/api/config',{'bilibili':{k:'wrong'}}).run().response[0]==400
    assert before==cfg.read_bytes()
    monkeypatch.setattr(app,'_panel_token',lambda:'')
    assert start()[0]==403
    assert not action('status')[1]['admin']


def test_qr_ticket_bound_to_actor_no_secret_or_automatic_write(cfg):
    before=cfg.read_bytes()
    code,attempt=action('start',{'method':'qr'},ADMIN)
    assert code==200 and 'fixture-ticket' not in str(attempt)
    token=dict(token=attempt['token'])
    assert action('poll',token)[0]==400
    candidate=action('poll',token,ADMIN)[1]
    assert candidate['state']=='confirm' and 'demo-A' not in str(candidate)
    assert confirm(candidate)[0]==400 and before==cfg.read_bytes()
    assert action('cancel',token,ADMIN)[0]==200 and confirm(candidate,actor=ADMIN)[0]==400
    assert before==cfg.read_bytes()


def test_replaced_expired_and_changed_session(cfg):
    old=start()[1];pending=start()[1]
    assert confirm(old)[0]==400
    routes._pending[pending['token']].deadline=0
    assert confirm(pending)[0]==400
    pending=start()[1]
    raw=app._read_raw_config();raw['bilibili']={'sessdata':'demo-B'};app._write_config(raw)
    assert confirm(pending)[0]==400 and app._load_cfg().bilibili.sessdata=='demo-B'


def test_managed_can_only_confirm_current(cfg,monkeypatch):
    monkeypatch.setenv('BILI_SESSDATA','demo-A')
    assert action('status')[1]['managed']
    before=cfg.read_bytes()
    assert start()[0]==400 and action('logout',{})[0]==400
    assert confirm(action('start',{'method':'current'})[1])[0]==200
    assert cfg.read_bytes()==before and action('status')[1]['owner_uid']=='42'


def test_account_busy_and_rollback(cfg,monkeypatch):
    before=cfg.read_bytes();pending=start()[1]
    app.STATE.running=True
    try:
        assert confirm(pending)[0]==409 and action('logout',{})[0]==409
    finally:
        app.STATE.running=False
    def failed(*args):raise OSError('do not expose')
    monkeypatch.setattr(routes,'_stage',failed)
    code,error=confirm(pending)
    assert code==503 and 'expose' not in str(error) and cfg.read_bytes()==before
    assert not action('status')[1]['owner_uid']


def test_rename_failure_does_not_bind_or_overwrite(cfg,monkeypatch):
    before=cfg.read_bytes()
    candidate=start()[1]
    original=routes.os.replace
    def fail(src,dst):
        if dst==cfg:
            raise OSError('simulated readonly config')
        return original(src,dst)
    monkeypatch.setattr(routes.os,'replace',fail)
    assert confirm(candidate)[0]==503 and cfg.read_bytes()==before
    assert not action('status')[1]['owner_uid']
    assert not list(cfg.parent.glob('.gaze-account-*'))


def test_cancel_inflight_never_reinstates_candidate(cfg,monkeypatch):
    before=cfg.read_bytes()
    attempt=action('start',{'method':'qr'})[1]
    request={'token':attempt['token']}
    def poll(key,settings):
        assert action('cancel',request)[0]==200
        return 'confirmed',replace(settings,sessdata='demo-A')
    monkeypatch.setattr(account,'poll_qr',poll)
    assert action('poll',request)[0]==400
    assert confirm(attempt)[0]==400 and cfg.read_bytes()==before


def test_double_scan_wrong_identity_after_logout(cfg):
    assert confirm(start('demo-B')[1],'43')[0]==200
    assert action('logout',{})[0]==200
    attempt=action('start',{'method':'qr'})[1]
    before=cfg.read_bytes()
    assert action('poll',dict(token=attempt['token']))[0]==400
    assert confirm(attempt)[0]==400 and cfg.read_bytes()==before
    assert action('status')[1]['owner_uid']=='43'


def test_cli_confirm_needs_matching_uid(cfg,monkeypatch):
    from gaze import cli
    monkeypatch.setenv('BILI_SESSDATA','demo-A')
    assert cli.main(['login-check'])==0 and not action('status')[1]['owner_uid']
    assert cli.main(['login-check','--confirm-uid','43'])==1 and not action('status')[1]['owner_uid']
    assert cli.main(['login-check','--confirm-uid','42'])==0 and action('status')[1]['owner_uid']=='42'
    monkeypatch.setenv('BILI_SESSDATA','demo-B')
    assert cli.main(['login-check'])==1 and action('status')[1]['owner_uid']=='42'
