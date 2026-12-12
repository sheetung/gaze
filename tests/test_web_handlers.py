"""静态回归：POST 处理器只能读一次请求体。

重复调用 `self._read_json()` 会阻塞在「等待更多字节」，表现为接口永久挂起
——这正是 /api/llm/models 上线时踩到的坑。

拆分后 do_POST 在 routes_digest.py，设置分支在 routes_settings.py，
两者都要覆盖。
"""

import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "gaze" / "web"


def _source(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def test_post_reads_body_once():
    for name in ("routes_digest.py", "routes_settings.py"):
        src = _source(name)
        assert src.count("self._read_json()") <= 1 or name.startswith("routes_settings"), (
            f"{name} 里重复调用 _read_json() 会让请求永久挂起"
        )
    src = _source("routes_digest.py")
    start = src.index("def do_POST")
    match = re.search(r"\n    def \w+", src[start + 10:])
    end = start + 10 + (match.start() if match else len(src) - start)
    assert src[start:end].count("self._read_json()") == 1


def test_llm_models_uses_outer_body():
    src = _source("routes_settings.py")
    assert '"/api/llm/models"' in src
    idx = src.index('"/api/llm/models"')
    segment = src[idx:idx + 1200]
    assert "self._read_json()" not in segment, "/api/llm/models 应复用外层 body"
    assert "body" in segment
