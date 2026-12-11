"""Backup controls have their own submit path and a confirmed, preview-only restore flow."""
import re
from pathlib import Path

UI = (Path(__file__).resolve().parents[1] / "gaze/web/ui.html").read_text(encoding="utf-8")


def test_backup_tab_is_separate_from_settings_save():
    assert 'data-stab="backup"' in UI and 'data-sgroup="backup"' in UI
    assert 'document.querySelector(".set-savebar").hidden=k==="backup"' in UI
    assert '<fieldset id="backupControls" disabled>' in UI
    assert 'status.allowed===true' in UI


def test_backup_transport_keeps_passwords_out_of_urls_and_storage():
    for endpoint in ('status', 'create', 'preview', 'restore'):
        assert f'"./api/backup/{endpoint}"' in UI
        assert f'./api/backup/{endpoint}?' not in UI
    for field in ('backupPassword', 'backupUnlock'):
        assert f'type="password" id="{field}"' in UI
    assert '"X-Gaze-Backup-Password":encodeURIComponent(password)' in UI
    code = UI[UI.index('var backupState='):UI.index('$("setTabs").addEventListener')]
    assert 'application/octet-stream' in code and 'body:file' in code
    assert not re.search(r'(localStorage|sessionStorage|console\.)', code)


def test_backup_restore_requires_token_parts_and_confirmation():
    start = UI.index('$("backupRestore").addEventListener')
    handler = UI[start:UI.index('$("setTabs").addEventListener', start)]
    confirm = handler.index('$("backupConfirmApply").addEventListener')
    assert 'dialog.showModal()' in handler[:confirm]
    assert '"./api/backup/restore"' not in handler[:confirm]
    assert 'window.confirm(' not in handler
    assert '!$("backupConfirmDialog").open||!backupState.token' in handler[confirm:]
    assert 'JSON.stringify({token:token,parts:parts})' in handler
    assert '$("backupUnlock").addEventListener("input",resetBackupPreview)' in UI
