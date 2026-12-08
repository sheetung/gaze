"""静态回归：POST 处理器只能读一次请求体。

重复调用 `self._read_json()` 会阻塞在「等待更多字节」，表现为接口永久挂起
——这正是 /api/llm/models 上线时踩到的坑。
"""

import pathlib
import re

APP = pathlib.Path(__file__).resolve().parent.parent / "gaze" / "web" / "app.py"


def test_post_reads_body_once():
    src = APP.read_text(encoding="utf-8")
    start = src.index("def do_POST")
    # 下一个同级方法定义
    match = re.search(r"\n    def \w+", src[start + 10:])
    end = start + 10 + (match.start() if match else len(src) - start)
    segment = src[start:end]

    assert segment.count("self._read_json()") == 1, (
        "do_POST 里只能调用一次 _read_json()，否则第二次会阻塞"
    )


def test_llm_models_uses_outer_body():
    src = APP.read_text(encoding="utf-8")
    idx = src.index('if path == "/api/llm/models":')
    nxt = src.index("if path ==", idx + 10)
    segment = src[idx:nxt]
    assert "self._read_json()" not in segment, (
        "/api/llm/models 分支应复用外层 body，不应再读一次"
    )
    assert "body.get(" in segment