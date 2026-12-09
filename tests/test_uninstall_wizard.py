"""Simulate the fnOS uninstall callback (bash) against a fake app file tree.

fnOS lays out per-app directories as ``<volume>/@appdata/com.gaze``,
``<volume>/@appconf/com.gaze`` and ``<volume>/@appcenter/com.gaze`` and exposes
them through TRIM_PKGVAR / TRIM_PKGETC / TRIM_APPDEST; the uninstall wizard
answer arrives as ``wizard_keep_data``.

The fixtures live under ``/tmp`` in POSIX form: that is how fnOS hands paths to
lifecycle scripts, and it keeps Git-for-Windows bash from mangling backslash
paths inside quoted strings.
"""

import json
import os
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "fnos" / "fnos-app" / "cmd" / "uninstall_callback"


def _find_bash() -> str | None:
    found = shutil.which("bash")
    if found:
        return found
    for candidate in (r"C:\Program Files\Git\usr\bin\bash.exe",
                      r"C:\Program Files\Git\bin\bash.exe"):
        if pathlib.Path(candidate).is_file():
            return candidate
    return None


BASH = _find_bash()


TMPDIR = pathlib.Path(os.environ.get("TEMP") or os.environ.get("TMP") or "C:/Windows/Temp")


def _bash_env() -> dict[str, str]:
    """Git-for-Windows bash needs its own bin dir on PATH for rm/mkdir/etc."""
    env = dict(os.environ)
    if BASH and os.name == "nt":
        usr_bin = str(pathlib.Path(BASH).parent)
        env["PATH"] = usr_bin + os.pathsep + env.get("PATH", "")
    env.pop("wizard_keep_data", None)
    env.pop("GAZE_PUBLISH_HOST", None)
    return env


def _bash_path(path: pathlib.Path) -> str:
    """Drive-letter path with forward slashes: readable by bash on both OSes."""
    return path.as_posix()


def _mk(name: str, *rel: str) -> pathlib.Path:
    base = TMPDIR / f"gaze-un-{name}"
    for part in rel:
        (base / part).mkdir(parents=True, exist_ok=True)
    return base


def _posix_tree(name: str) -> pathlib.Path:
    """Create the fake volume and return its POSIX path."""
    shutil.rmtree(TMPDIR / f"gaze-un-{name}", ignore_errors=True)
    root = _mk(name, "@appdata/com.gaze/data", "@appconf/com.gaze",
               "@apphome/com.gaze", "@appdata/other.app", "@appcenter/com.gaze")
    for rel, text in {
        "@appdata/com.gaze/data/gaze.sqlite3": "db",
        "@appdata/com.gaze/app.log": "log",
        "@appconf/com.gaze/config.toml": "cfg",
        "@appconf/com.gaze/port.conf": "8787",
        "@apphome/com.gaze/profile.json": "home",
        "@appdata/other.app/keep.txt": "other",
        "@appcenter/com.gaze/app.py": "code",
    }.items():
        (root / rel).write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def tree(tmp_path):
    if BASH is None:
        pytest.skip("bash not available")
    name = tmp_path.name.replace("\\", "_").replace("/", "_")[-24:]
    created = []

    def build() -> pathlib.Path:
        root = _posix_tree(name)
        created.append(root)
        return root

    yield build
    for root in created:
        shutil.rmtree(root, ignore_errors=True)


def _run(root: pathlib.Path, *, choice: str | None, appname: str = "com.gaze",
         var: str | None = None, etc: str | None = None, dest: str | None = None) -> dict:
    env = _bash_env()
    if choice is not None:
        env["wizard_keep_data"] = choice
    env.update({
        "TRIM_PKGVAR": var if var is not None else _bash_path(root / "@appdata" / "com.gaze"),
        "TRIM_PKGETC": etc if etc is not None else _bash_path(root / "@appconf" / "com.gaze"),
        "TRIM_APPDEST": dest if dest is not None else _bash_path(root / "@appcenter" / "com.gaze"),
        "TRIM_APPNAME": appname,
        "TRIM_TEMP_LOGFILE": _bash_path(root / "msg.txt"),
    })
    proc = subprocess.run([BASH, str(SCRIPT)], env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)
    msg = pathlib.Path(_bash_path(root / "msg.txt"))
    return {
        "exit": proc.returncode,
        "stderr": proc.stderr.strip(),
        "message": msg.read_text(encoding="utf-8").strip() if msg.exists() else "",
        "data": (root / "@appdata" / "com.gaze" / "data").exists(),
        "log": (root / "@appdata" / "com.gaze" / "app.log").exists(),
        "config": (root / "@appconf" / "com.gaze" / "config.toml").exists(),
        "port": (root / "@appconf" / "com.gaze" / "port.conf").exists(),
        "other_app": (root / "@appdata" / "other.app" / "keep.txt").exists(),
        "home": (root / "@apphome" / "com.gaze" / "profile.json").exists(),
        "code": (root / "@appcenter" / "com.gaze" / "app.py").exists(),
    }


@pytest.mark.parametrize("choice", [None, "keep", "", "DELETE", "delete-please"])
def test_anything_but_delete_keeps_user_data(tree, choice):
    result = _run(tree(), choice=choice)
    assert result["exit"] == 0, result["stderr"]
    assert result["data"] and result["config"] and result["log"] and result["port"]
    assert result["other_app"] and result["home"] and result["code"]


def test_delete_removes_owned_data_only(tree):
    result = _run(tree(), choice="delete")
    assert result["exit"] == 0, result["stderr"] + result["message"]
    assert not result["data"] and not result["log"]
    assert not result["config"] and not result["port"]
    assert not result["code"]
    assert result["other_app"] and result["home"]


@pytest.mark.parametrize("case", ["wrong_appname", "wrong_var", "wrong_dest",
                                  "missing_var", "traversal"])
def test_delete_refuses_unexpected_targets(tree, case):
    root = tree()
    kwargs = {
        "wrong_appname": {"appname": "evil"},
        "wrong_var": {"var": _bash_path(root / "@appdata" / "other.app")},
        "wrong_dest": {"dest": _bash_path(root / "@appdata" / "other.app")},
        "missing_var": {"var": _bash_path(root / "nope")},
        "traversal": {"var": _bash_path(root / "@appdata" / "com.gaze") + "/../other.app"},
    }[case]
    result = _run(root, choice="delete", **kwargs)
    assert result["exit"] == 1, case
    assert result["message"], case
    assert (root / "@appdata/com.gaze/data/gaze.sqlite3").exists()
    assert (root / "@appdata/other.app/keep.txt").exists()


def test_uninstall_wizard_offers_keep_and_delete():
    steps = json.loads((ROOT / "fnos" / "fnos-app" / "wizard" / "uninstall")
                       .read_text(encoding="utf-8"))
    item = next(i for st in steps for i in st.get("items", [])
                if i.get("field") == "wizard_keep_data")
    assert sorted(o["value"] for o in item["options"]) == ["delete", "keep"]
    assert item["initValue"] == "keep"
