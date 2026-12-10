"""Release 正文只讲「更新内容 + 安装方式」。

正文由 scripts/release_notes.py 从 manifest 的 changelog 里取当前版本那一段，
既不手写（容易忘更新），也不再塞签名教程（未签名包本来就能手动装）。
"""

import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF_TEXT = (ROOT / ".github" / "workflows" / "fnos-package.yml").read_text(encoding="utf-8")
WF = yaml.safe_load(WF_TEXT)


def _release_steps():
    return WF["jobs"]["release"]["steps"]


def test_release_has_exactly_one_upload_step():
    names = [s.get("name") or s.get("uses") for s in _release_steps()]
    assert names.count("上传到 Release") == 1, names


def test_release_body_comes_from_the_generated_notes_step():
    upload = [s for s in _release_steps() if s.get("name") == "上传到 Release"][0]
    assert upload["with"]["body"] == "${{ steps.notes.outputs.body }}"
    assert any(s.get("id") == "notes" for s in _release_steps())


def test_notes_step_writes_install_section_only():
    step = [s for s in _release_steps() if s.get("name") == "生成 Release 说明"][0]
    run = step["run"]
    assert "release_notes.py" in run
    assert "## 更新内容" in run
    assert "### 安装" in run
    assert "手动安装" in run
    # 不再提签名流程
    assert "--cert" not in run and "--key" not in run


def test_notes_script_returns_only_the_current_version(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts" / "release_notes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    manifest = tmp_path / "manifest"
    manifest.write_text(
        "appname=com.gaze\n"
        "version=0.3.25\n"
        "changelog=0.3.25：这一版干了甲。0.3.24：上一版干了乙。0.3.23：更早干了丙\n",
        encoding="utf-8",
    )
    assert mod.build_notes(manifest) == "这一版干了甲。"


def test_notes_script_falls_back_when_manifest_missing(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts" / "release_notes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.build_notes(tmp_path / "nope") == mod.FALLBACK


def test_real_manifest_changelog_starts_with_current_version():
    """防止发版时忘了写 changelog —— 第一条必须是当前版本。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts" / "release_notes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    import re

    version = re.search(r'__version__\s*=\s*"([^"]+)"',
                        (ROOT / "gaze" / "__init__.py").read_text(encoding="utf-8")).group(1)
    manifest_text = (ROOT / "fnos" / "fnos-app" / "manifest").read_text(encoding="utf-8")
    changelog = next(l for l in manifest_text.splitlines() if l.startswith("changelog="))
    assert changelog.startswith(f"changelog={version}：")
    notes = mod.build_notes(ROOT / "fnos" / "fnos-app" / "manifest")
    assert notes and notes != mod.FALLBACK
