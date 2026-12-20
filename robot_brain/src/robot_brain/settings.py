"""各进程的配置读取：启动器从 deploy 的 TOML 生成 JSON，进程按自己的 dataclass 读（ADR-0006 第 5 条和补充）。

不认识的字段、类型不对、缺必填字段都报错，启动前就发现。
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from typing import Any

_SCALARS = {"str": str, "int": int, "float": (int, float), "bool": bool}


def _check(value: Any, hint: Any, where: str) -> None:
    """按字段的类型注解查 JSON 值：只管配置里会出现的几种类型。"""
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType):
        options = typing.get_args(hint)
        if value is None and type(None) in options:
            return
        hint = next(t for t in options if t is not type(None))
        origin = typing.get_origin(hint)
    if hint in (str, int, float, bool):
        want = _SCALARS[hint.__name__]
        if (isinstance(value, bool) and hint is not bool) or not isinstance(value, want):
            raise ValueError(f"{where} 应该是 {hint.__name__}，现在是 {json.dumps(value, ensure_ascii=False)}")
    elif (origin or hint) is dict and not isinstance(value, dict):
        raise ValueError(f"{where} 应该是对象")


def _item_class(hint: Any) -> type | None:
    """list[某个 dataclass] 的元素类型（TOML 的表数组）；别的类型返回 None。"""
    if typing.get_origin(hint) is list:
        args = typing.get_args(hint)
        if len(args) == 1 and dataclasses.is_dataclass(args[0]):
            return args[0]
    return None


def build(cls: type, raw: Any, where: str) -> Any:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} 应该是对象")
    hints = typing.get_type_hints(cls)
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(raw) - names)
    if unknown:
        raise ValueError(f"{where} 有不认识的字段：{', '.join(unknown)}")
    values = {}
    for key, value in raw.items():
        hint = hints[key]
        item = _item_class(hint)
        if dataclasses.is_dataclass(hint):
            value = build(hint, value, f"{where}.{key}")
        elif item is not None:
            if not isinstance(value, list):
                raise ValueError(f"{where}.{key} 应该是列表")
            value = [build(item, v, f"{where}.{key}[{i}]") for i, v in enumerate(value)]
        else:
            _check(value, hint, f"{where}.{key}")
        values[key] = value
    try:
        return cls(**values)
    except TypeError as e:  # 缺必填字段
        missing = sorted(f.name for f in dataclasses.fields(cls)
                         if f.name not in raw and f.default is dataclasses.MISSING
                         and f.default_factory is dataclasses.MISSING)
        raise ValueError(f"{where} 缺少字段：{', '.join(missing) or e}") from e
