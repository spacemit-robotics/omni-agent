"""启动时只读选中的插件声明。现场配置能选名字，不能指定 Python 模块或命令。"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

GROUP = "omni_agent.plugins"
HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[2] if HERE.parents[1].name == "deploy" else None
if SOURCE:
    # 源码和 wheel 使用同一模块名，开发时也能 python -m omni_agent.plugins.intent。
    __path__.append(str(SOURCE / "plugins"))
KINDS = ("voice", "judge")


@dataclass(frozen=True)
class Plugin:
    """启动器只拿装配结果。外部服务给 socket，本机判断进程给模块和启动参数。"""

    name: str
    socket: str = ""
    group: str = ""
    module: str = ""
    args: tuple[str, ...] = ()


def _manifest(name: str) -> tuple[str, Path]:
    """入口点指向带有 plugin.toml 的包。这里只定位文件，不执行第三方代码。"""
    matches = []
    if SOURCE:
        project = tomllib.loads((SOURCE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        module = project["entry-points"][GROUP].get(name)
        if module:
            matches.append((module, SOURCE / "plugins" / module.rsplit(".", 1)[-1]))
    for ep in metadata.entry_points(group=GROUP):
        if ep.name != name:
            continue
        if SOURCE and ep.dist and ep.dist.name == project["name"]:
            continue  # 从源码运行时优先使用当前检出的内置插件
        if not ep.dist or not all(part.isidentifier() for part in ep.value.split(".")):
            raise ValueError(f"插件 {name!r} 的入口点必须是 Python 包名")
        package = ep.dist.locate_file(ep.value.replace(".", "/"))
        matches.append((ep.value, package))
    if not matches:
        raise ValueError(f"没有安装插件 {name!r}")
    if len(matches) != 1:
        raise ValueError(f"插件 {name!r} 重复注册")
    module, directory = matches[0]
    return module, directory / "plugin.toml"


def _spec(kind: str, name: str) -> dict[str, Any]:
    if name == "direct":
        return {}
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
        raise ValueError(f"无效的插件名 {name!r}")
    try:
        module, path = _manifest(name)
        spec = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"读不了插件 {name!r} 的声明：{e}") from None
    if spec.get("kind") != kind:
        raise ValueError(f"插件 {name!r} 不能提供 {kind}")
    if kind == "voice" and "require_controller" in spec:
        raise ValueError(f"{path} 不支持 require_controller 选项，所有语音服务都必须授予 controller 角色")
    if kind == "judge":
        spec["module"] = module
        for key in ("options", "paths", "required"):
            items = spec.get(key, [])
            if not isinstance(items, list) or not all(
                    isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9_]*", v) for v in items):
                raise ValueError(f"{path} 的 {key} 应为参数名列表")
        options = set(spec.get("options", []))
        if options & {"socket", "setup", "group", "provider"} or set(spec.get("paths", [])) - options:
            raise ValueError(f"{path} 声明了保留参数或未知路径参数")
        if set(spec.get("required", [])) - options:
            raise ValueError(f"{path} 声明了未知的必填参数")
    return spec


def _resolve(kind: str, name: str, settings: dict[str, Any], where: str) -> Plugin:
    spec = _spec(kind, name)
    if kind == "voice" or name == "direct":
        socket = settings.pop("socket", spec.get("socket", ""))
        group = settings.pop("group", "")
        if settings:
            raise ValueError(f"[{where}] 直连时只认 socket、group，多了 {', '.join(sorted(settings))}")
        if kind == "voice" and not socket:
            raise ValueError(f"[{where}] socket 要填")
        if not isinstance(socket, str) or not os.path.isabs(socket):
            raise ValueError(f"{where}.socket 要写绝对路径，现在是 {socket!r}")
        if not isinstance(group, str):
            raise ValueError(f"{where}.group 要写组名")
        return Plugin(name, socket, group)

    # 模块来自安装包的入口点。模型和 SDK 留到独立的服务进程再加载。
    if "group" in settings:
        raise ValueError(f"{where}.group 只给自己起的判断服务用（写了 socket 的）")
    if "socket" in settings:
        raise ValueError("判断插件的 socket 由启动器填，已有判断服务请用 direct")
    for key in spec.get("required", []):
        if key not in settings or settings[key] == "":
            raise ValueError(f"{where}.{key} 要填")
    if "setup" in settings:
        raise ValueError("判断插件使用当前 Python 环境，不支持 plugins.judge.setup")
    for key in spec.get("paths", []):
        path = settings.get(key, "")
        if not isinstance(path, str) or (path and not Path(path).exists()):
            raise ValueError(f"{where}.{key} 指的 {path} 不存在")
    args = []
    for key in spec.get("options", []):
        if key in settings:
            args += ["--" + key.replace("_", "-"), str(settings.pop(key))]
    if settings:
        raise ValueError(f"[{where}] 不认识的字段：{', '.join(sorted(settings))}")
    return Plugin(name, module=spec["module"], args=tuple(args))


def select(cfg: dict[str, Any], problems: list[str]) -> dict[str, Plugin]:
    """按已实现的契约选服务。只有提供方可扩展，运动权限和接口语义由核心决定。"""
    sections = cfg.get("plugins", {})
    if not isinstance(sections, dict):
        problems.append("plugins 应该是一个表（[plugins]）")
        return {}
    selected = {}
    for kind, raw in sections.items():
        where = f"plugins.{kind}"
        if kind not in KINDS:
            problems.append(f"不支持的插件接口 [{where}]")
            continue
        if not isinstance(raw, dict):
            problems.append(f"[{where}] 应该是一个表")
            continue
        settings = dict(raw)
        name = settings.pop("provider", None)
        if not name:
            problems.append(f"[{where}] 要写 provider")
            continue
        try:
            selected[kind] = _resolve(kind, name, settings, where)
        except ValueError as e:
            problems.append(str(e))
    return selected
