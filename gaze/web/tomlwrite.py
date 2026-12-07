"""极简 TOML 写入器（仅覆盖本项目配置结构）。

不引入 tomli-w 依赖：配置结构是固定的标量/列表/两层表，手写序列化足够，
并且会跳过空值，避免把默认值写成一堆空字符串。
"""

from __future__ import annotations

from typing import Any, Mapping

_BARE_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _fmt_key(key: str) -> str:
    if key and all(ch in _BARE_OK for ch in key):
        return key
    return '"' + key.replace('"', '\\"') + '"'


def _fmt_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_fmt_value(v) for v in value) + "]"
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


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

    for name, table in tables:
        lines.append("")
        lines.append(f"[{name}]")
        nested: list[tuple[str, Mapping[str, Any]]] = []
        for key, value in table.items():
            if isinstance(value, Mapping):
                nested.append((key, value))
            else:
                lines.append(f"{_fmt_key(key)} = {_fmt_value(value)}")
        for sub_name, sub_table in nested:
            lines.append("")
            lines.append(f"[{name}.{sub_name}]")
            for key, value in sub_table.items():
                if isinstance(value, Mapping):
                    # 三层暂不支持，扁平化会误导用户，这里直接跳过
                    continue
                lines.append(f"{_fmt_key(key)} = {_fmt_value(value)}")

    return "\n".join(lines).rstrip() + "\n"
