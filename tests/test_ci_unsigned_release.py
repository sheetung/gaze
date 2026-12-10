"""CI 只能用未签名包：公开仓库不放签名私钥。

这条约束很实际——一旦有人「顺手」把签名步骤加回 workflow 并配上 Secrets，
私钥就长期驻留在一个任何人都能提 PR 的公开仓库里。
"""

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = (ROOT / ".github" / "workflows" / "fnos-package.yml").read_text(encoding="utf-8")
FNOS_README = (ROOT / "fnos" / "README.md").read_text(encoding="utf-8")


def _release_steps():
    import yaml

    data = yaml.safe_load(WF)
    return data["jobs"]["release"]["steps"]


def test_release_uses_nosign_and_never_reads_signing_secrets():
    """只看真正会被执行的 run 脚本；Release 正文里的「自己签名」教程是给人看的，不算。"""
    scripts = "\n".join(s.get("run", "") for s in _release_steps())
    for banned in ("FN_APP_KEY", "FN_APP_CERT", "secrets.", "--key ", "--cert "):
        assert banned not in scripts, f"CI 的 run 脚本不该引用 {banned}"
    assert "fnpack build --nosign" in scripts


def test_release_verifies_package_is_actually_unsigned():
    release = WF[WF.index("release:"):]
    # 断言包里没有 signature.json，防止误发签名包/误以为已签名
    assert "META-INF/signature.json" in release
    assert "拒绝发布" in release


def test_release_checks_tag_matches_version():
    release = WF[WF.index("release:"):]
    assert "GITHUB_REF_NAME#v" in release
    assert "请先统一版本号" in release


def test_release_body_is_short_and_mentions_manual_install():
    """未签名包也能手动安装，正文只留必要信息。"""
    body = WF[WF.index("body: |"):]
    body = body[: body.index("      - name:")] if "      - name:" in body else body
    assert "未签名" in body
    assert "手动安装" in body
    # 不再有吓人的「请勿安装」和长篇三条方案
    assert "请勿直接" not in body
    assert len(body.splitlines()) < 20


def test_fnos_readme_says_unsigned_packages_can_be_installed():
    assert "可以直接装" in FNOS_README
    assert "开发者模式" not in FNOS_README


def test_release_artifact_name_is_marked_unsigned():
    assert re.search(r"com\.gaze-\$\{VERSION\}-unsigned\.fpk", WF)


def test_fnos_readme_explains_why_ci_does_not_sign():
    assert "CI 为什么不签名" in FNOS_README
    assert "FN_APP_KEY" not in FNOS_README
    # 给出自签名的可行路径
    assert "fnpack build --key" in FNOS_README


def test_fnos_readme_no_longer_claims_it_pulls_an_image():
    assert "首次启动会拉取" not in FNOS_README
    assert "源码直跑" in FNOS_README
