"""部署路径：默认拉官方镜像，本地构建走 override。"""

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
BUILD = yaml.safe_load((ROOT / "docker-compose.build.yml").read_text(encoding="utf-8"))
WF = yaml.safe_load((ROOT / ".github" / "workflows" / "fnos-package.yml").read_text(encoding="utf-8"))
README = (ROOT / "README.md").read_text(encoding="utf-8")
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")


def test_default_compose_pulls_the_published_image():
    svc = BASE["services"]["gaze"]
    assert "build" not in svc, "默认文件不应带 build，否则 up -d 会在本地构建"
    image = svc["image"]
    assert image.startswith("ghcr.io/sheetung/gaze")
    assert "GAZE_IMAGE_TAG" in image


def test_build_override_adds_build_without_changing_image_name():
    svc = BUILD["services"]["gaze"]
    assert "build" in svc and svc["build"]["context"] == "."
    # 只补 build，不覆盖 image（base 里的 image 名继续生效）
    assert "image" not in svc


def test_compose_still_persists_data_and_config():
    svc = BASE["services"]["gaze"]
    joined = " ".join(svc["volumes"])
    assert "./data:/app/data" in joined
    assert "./config:/app/config" in joined


def test_workflow_pushes_latest_sha_and_version_tags():
    job = WF["jobs"]["image"]
    script = "\n".join(s.get("run", "") for s in job["steps"])
    assert "${IMAGE}:latest" in script
    assert "${IMAGE}:${GITHUB_SHA}" in script
    assert "${IMAGE}:${GITHUB_REF_NAME}" in script
    assert "GITHUB_REF_TYPE" in script, "只在 tag 上推版本标签，别给分支推"


def test_readme_documents_pulling_instead_of_building():
    assert "docker compose pull" in README
    assert "docker-compose.build.yml" in README
    assert "GAZE_IMAGE_TAG" in README


def test_env_example_documents_image_tag():
    assert "GAZE_IMAGE_TAG" in ENV_EXAMPLE
