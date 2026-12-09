"""Keep the install metadata in step with the runtime and its web assets."""

import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parents[1]


def test_python_requirement_and_test_dependencies():
    with (ROOT / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    python = SpecifierSet(project["requires-python"])
    assert "3.10.99" not in python and "3.11" in python
    dev = {Requirement(dep).name.lower() for dep in project["optional-dependencies"]["dev"]}
    assert {"pytest", "pytest-asyncio", "pillow"} <= dev


def test_package_data_covers_the_web_ui_and_assets():
    with (ROOT / "pyproject.toml").open("rb") as f:
        patterns = tomllib.load(f)["tool"]["setuptools"]["package-data"]["gaze"]
    for path in ("web/ui.html", "web/assets/logo.svg", "web/assets/logo.png",
                 "web/assets/alipay.png", "web/assets/wechat.png"):
        assert (ROOT / "gaze" / path).is_file()
        assert any(fnmatchcase(path, pattern) for pattern in patterns), path
