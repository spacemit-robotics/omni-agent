"""能力目录：本体能力和 MCP 工具，按实际接上的建。见 ADR-0004「能力目录」。"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from robot_brain.component import Component

if TYPE_CHECKING:
    from robot_brain.body import Body
    from robot_brain.senses import Senses


@dataclass(frozen=True)
class Capability:
    """统一字段（能力目录第 2 条）。id 带提供方前缀，例如 body:move_relative。"""

    id: str
    provider: str          # body / mcp / sense
    local_id: str          # 提供方自己的 id（本体契约的 capability_id）
    kind: str              # motion / non_motion / query
    title: str
    description: str
    risk: str              # normal / elevated / high
    input_schema: dict[str, Any]
    expected_effects: list[str]
    resumable: bool
    max_duration_s: float
    standard_id: str | None = None
    learned: bool = False
    operator_checks: list[str] = field(default_factory=list)
    available: bool = True
    unavailable_reason: str | None = None

    @property
    def motion(self) -> bool:
        return self.kind == "motion"

    def brief(self) -> dict[str, Any]:
        """给慢脑的快照：选能力、填参数要用的字段。"""
        out: dict[str, Any] = {"id": self.id, "title": self.title}
        if self.description:
            out["description"] = self.description
        out.update(kind=self.kind, risk=self.risk, params=self.input_schema)
        if self.learned:
            out["learned"] = True
        if not self.available:
            out["available"] = False
            out["unavailable_reason"] = self.unavailable_reason or ""
        return out


def from_body(d: dict[str, Any]) -> Capability:
    """本体契约的能力描述符 → 目录项。"""
    checks = d.get("operator_checks") or []
    return Capability(
        id=f"body:{d['capability_id']}", provider="body", local_id=d["capability_id"], kind=d["kind"],
        title=d.get("title", d["capability_id"]), description=d.get("description", ""),
        risk=d.get("risk_class", "high"), input_schema=d.get("input_schema") or {"type": "object"},
        expected_effects=list(d.get("expected_effects") or []), resumable=bool(d.get("resumable")),
        max_duration_s=float(d.get("max_duration_s") or 60), standard_id=d.get("standard_id"),
        learned=bool(d.get("learned")), operator_checks=[checks] if isinstance(checks, str) else list(checks),
        available=d.get("available", True) is not False, unavailable_reason=d.get("unavailable_reason"))


class Catalog(Component):
    """合并本体能力和感官能力（MCP 工具待接），随上下线更新。"""

    name = "catalog"

    def __init__(self, body: Body, senses: Senses) -> None:
        self.body = body
        self.senses = senses
        self.items: dict[str, Capability] = {}
        self.listeners: list[Callable[[], None]] = []   # 目录变化时调用（仲裁器推快照给慢脑）
        body.listeners.append(self._body_changed)

    def _body_changed(self, what: str) -> None:
        if what != "capabilities":
            return
        items = {c.id: c for c in (from_body(d) for d in self.body.capabilities)}
        if items == self.items:
            return
        self.items = items
        for fn in self.listeners:
            fn()

    def get(self, cap_id: str) -> Capability | None:
        return self.items.get(cap_id)

    def snapshot(self) -> list[dict[str, Any]]:
        return [c.brief() for c in self.items.values()]


# ---- 参数检查：只管描述符里常用的那部分 JSON Schema，完整校验在 runtime（invalid_args） ----

_TYPES: dict[str, Any] = {"string": str, "number": (int, float), "integer": int, "boolean": bool,
                          "object": dict, "array": list}


def _show(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _check_value(name: str, value: Any, schema: dict[str, Any]) -> str | None:
    want = schema.get("type")
    if isinstance(want, str) and want in _TYPES:
        if isinstance(value, bool) and want not in ("boolean",):
            return f"{name} 应该是 {want}，现在是 {_show(value)}"
        if not isinstance(value, _TYPES[want]):
            return f"{name} 应该是 {want}，现在是 {_show(value)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{name} 只能是 {' / '.join(map(str, schema['enum']))}，现在是 {_show(value)}"
    if "const" in schema and value != schema["const"]:
        return f"{name} 只能是 {_show(schema['const'])}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        lo, hi = schema.get("minimum"), schema.get("maximum")
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            span = f"{lo if lo is not None else ''}–{hi if hi is not None else ''}"
            return f"{name} 应该在 {span} 之间，现在是 {_show(value)}"
        xlo, xhi = schema.get("exclusiveMinimum"), schema.get("exclusiveMaximum")
        if (xlo is not None and value <= xlo) or (xhi is not None and value >= xhi):
            return f"{name} 超出范围，现在是 {_show(value)}"
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            return f"{name} 的长度不对"
    return None


def check_args(schema: dict[str, Any], args: Any) -> tuple[dict[str, Any], str | None]:
    """补上默认值（能力描述符的 default，快脑第 6 条），再按 schema 查。返回 (补好的参数, 错误说明或 None)。"""
    if not isinstance(args, dict):
        return {}, "args 应该是对象"
    props: dict[str, Any] = schema.get("properties") or {}
    out = dict(args)
    for name, sub in props.items():
        if name not in out and isinstance(sub, dict) and "default" in sub:
            out[name] = sub["default"]
    missing = [n for n in schema.get("required") or [] if n not in out]
    if missing:
        return out, f"缺少参数 {', '.join(missing)}"
    if schema.get("additionalProperties") is False:
        extra = sorted(set(out) - set(props))
        if extra:
            return out, f"不认识的参数 {', '.join(extra)}"
    for name, value in out.items():
        sub = props.get(name)
        if isinstance(sub, dict):
            err = _check_value(name, value, sub)
            if err:
                return out, err
    return out, None
