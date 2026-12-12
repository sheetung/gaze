"""极简 TOML 写入器（支持任意深度嵌套表）。

修复点：旧版只处理两层嵌套，遇到 ``[transcript.asr.local]`` 这种三层表会**静默丢弃**，
导致「面板保存一次，ASR 配置就没了」。现在递归输出所有层级。
"""

from __future__ import annotations

from typing import Any, Mapping

_BARE_OK = set(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789_-"
)


def _fmt_key(key: str) -> str:
    if key and all(ch in _BARE_OK for ch in key):
        return key
    escaped = (str(key).replace("\\", "\\\\").replace('"', '\\"')
               .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return '"' + escaped + '"'


def _fmt_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, Mapping):
                raise ValueError("暂不支持「表数组」，请改用普通列表或标量")
        return "[" + ", ".join(_fmt_value(v) for v in value) + "]"
    text = str(value)
    escaped = (text.replace("\\", "\\\\").replace('"', '\\"')
               .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{escaped}"'


def _table_path(path: list[str]) -> str:
    return ".".join(_fmt_key(part) for part in path)


def dump_toml(data: Mapping[str, Any], *, header: str = "") -> str:
    lines: list[str] = []
    if header:
        for line in header.strip().splitlines():
            lines.append(f"# {line}" if line.strip() else "#")
        lines.append("")

    scalars: list[tuple[str, Any]] = []
    tables: list[tuple[str, Mapping[str, Any]]] = []
    for key, value in data.items():
        if isinstance(value, Mapping):
            tables.append((key, value))
        else:
            scalars.append((key, value))

    for key, value in scalars:
        lines.append(f"{_fmt_key(key)} = {_fmt_value(value)}")

    def emit(path: list[str], table: Mapping[str, Any]) -> None:
        lines.append("")
        lines.append(f"[{_table_path(path)}]")
        nested: list[tuple[str, Mapping[str, Any]]] = []
        for key, value in table.items():
            if isinstance(value, Mapping):
                nested.append((key, value))
            else:
                lines.append(f"{_fmt_key(key)} = {_fmt_value(value)}")
        for key, sub in nested:
            emit(path + [key], sub)

    for name, table in tables:
        emit([name], table)

    return "\n".join(lines).rstrip() + "\n"
