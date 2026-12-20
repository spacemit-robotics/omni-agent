"""本机配置：读 robot.toml、合并包里的模板，拆成各进程自己的那份（ADR-0006 第 5 条和补充）。

各进程那几段的字段和校验在各进程自己的代码里（`--check`），这里只做：
- 合并：本机配置里写了的覆盖模板（表逐层合并，其余整个替换）；
- 拆分：每个进程只拿它用得到的段，套接字、数据目录按固定位置填；
- 跨进程的校验：停止源、唤醒（语音前端）、开了哪些进程、依赖在不在。
"""

from __future__ import annotations

import copy
import grp
import os
import re
import shlex
import stat
import tomllib
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

from omni_agent import plugins

PACKAGE = "spacemit-omni-agent"
USER = "omni-agent"                    # 服务用户和它的组
TEMPLATES = Path(__file__).parent / "templates"
RUNTIME_ENTRY_POINTS = "omni_agent.runtimes"   # 本体 runtime 包注册的入口点组
STOP_SOURCES = ("remote", "estop", "app")       # 遥控、硬件急停、App 停止
ORDER = ("runtime", "judge", "core", "planner")  # 启动顺序（ADR-0006 第 3 条）
KNOWN = {"plugins", "template", "interaction", "stop_sources", "robot", "runtime", "planner", "core"}
NOT_YET = {"vision": "视觉", "camera_owner": "视觉", "display": "显示", "mcp": "MCP 工具"}


@dataclass(frozen=True)
class Paths:
    """固定位置（ADR-0006）。root 只给开发和测试用：整套目录挪到别处。"""

    root: Path = Path("/")

    @property
    def etc(self) -> Path:
        return self.root / "etc/omni-agent"

    @property
    def site(self) -> Path:
        return self.etc / "robot.toml"

    @property
    def secrets(self) -> Path:
        return self.etc / "secrets.env"

    @property
    def run(self) -> Path:
        return self.root / "run/omni-agent"

    @property
    def state(self) -> Path:
        return self.root / "var/lib/omni-agent"

    @property
    def units(self) -> Path:
        return self.root / "etc/systemd/system"

    @property
    def vendor_units(self) -> Path:
        return self.root / "usr/lib/systemd/system"

    @property
    def command(self) -> Path:
        return self.root / "usr/local/bin/omni-agent"

    def socket(self, name: str) -> Path:
        return self.run / f"{name}.sock"


@dataclass
class Proc:
    """启动器拉起的一个进程：python -m <module> [--check] [--config <json>] <args>。"""

    name: str
    title: str
    module: str
    config: dict[str, Any] | None      # 写成 JSON 交给 --config；None = 只用命令行参数
    args: list[str] = field(default_factory=list)
    setup: str = ""  # 启动前先 source 的环境脚本（例如 ROS 的 setup.bash）；写了还接上系统的 Python 包
    groups: list[str] = field(default_factory=list)  # 额外加入的组：连外部组件按组授权的套接字
    secrets: bool = False              # 注入 secrets.env：只有慢脑要模型的 key
    checkable: bool = True             # 有轻量的 --check；判断服务的 --check 要加载模型，不调

    def command(self, python: str, config: Path | None, check: bool = False) -> list[str]:
        # 写了 setup 的用系统装的软件（apt 装的 ROS 要系统的 numpy）：系统的包接在虚拟环境后面（system_site.py）
        argv = [python, "-m", *(["omni_agent.system_site"] if self.setup else []), self.module]
        if check:
            argv.append("--check")
        if self.config is not None:
            argv += ["--config", str(config)]
        argv += self.args
        if self.setup:
            argv = ["/bin/bash", "-c", f"source {shlex.quote(self.setup)} && exec {shlex.join(argv)}"]
        return argv


@dataclass
class Plan:
    procs: dict[str, Proc] = field(default_factory=dict)   # 按启动顺序
    problems: list[str] = field(default_factory=list)      # 不通过的原因
    warnings: list[str] = field(default_factory=list)      # 能起，但要知道的
    providers: dict[str, str] = field(default_factory=dict)  # 接口 → 选中的插件


class ConfigError(Exception):
    pass


def templates() -> list[str]:
    return sorted(p.stem for p in TEMPLATES.glob("*.toml"))


def merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def load(site: Path) -> tuple[dict[str, Any], str]:
    """读本机配置并合并它指定的模板，返回 (合并后的配置, 模板名)。"""
    try:
        raw = tomllib.loads(site.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            f"没有配置 {site}。请用 --config 指定应用配置，或用 omni-agent enable --config 导入") from None
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"读不了 {site}：{e}") from None
    name = raw.pop("template", "")
    if not name:
        return raw, ""
    if not isinstance(name, str) or name not in templates():
        raise ConfigError(f"template = {name!r} 没有这个模板，可选：{'、'.join(templates())}")
    path = TEMPLATES / f"{name}.toml"
    return merge(tomllib.loads(path.read_text(encoding="utf-8")), raw), name


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE 一行一个，# 开头是注释；systemd 的 EnvironmentFile 和开发机的 .env 都是这个格式。"""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def runtime_module(name: str) -> str | None:
    matches = [ep.module for ep in metadata.entry_points(group=RUNTIME_ENTRY_POINTS) if ep.name == name]
    if len(matches) > 1:
        raise ConfigError(f"本体 runtime {name!r} 重复注册：{', '.join(sorted(matches))}")
    return matches[0] if matches else None


def group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except (KeyError, ValueError):
        return False


def plan(cfg: dict[str, Any], paths: Paths) -> Plan:
    """拆成各进程的配置，顺带做跨进程的校验。各进程自己那几段的字段由它的 --check 管。"""
    cfg = copy.deepcopy(cfg)
    out = Plan()
    problems, warnings = out.problems, out.warnings
    for key in cfg:
        if key in NOT_YET:
            problems.append(f"{NOT_YET[key]}还没接，先去掉 {key}")
        elif key in ("voice", "judge"):
            problems.append(f"请将 [{key}] 迁移到 [plugins.{key}] 并指定 provider")
        elif key not in KNOWN:
            problems.append(f"不认识的配置项 {key}")

    def table(key: str) -> dict[str, Any]:
        value = cfg.get(key, {})
        if not isinstance(value, dict):
            problems.append(f"{key} 应该是一个表（[{key}]）")
            return {}
        return value

    def filled_by_launcher(section: dict[str, Any], where: str, keys: tuple[str, ...]) -> None:
        for key in keys:
            if key in section:
                problems.append(f"{where}.{key} 由启动器按固定位置填，不要写")

    # 缺语音配置或拼错模式都不能自动绕过唤醒即停。
    interaction = cfg.get("interaction", "voice")
    if interaction not in ("voice", "text"):
        problems.append('interaction 只能是 "voice" 或 "text"')
    text_only = interaction == "text"
    stops = cfg.get("stop_sources", [])
    if not isinstance(stops, list) or not stops:
        problems.append(
            '至少声明一个停止来源：stop_sources = ["remote"]（remote 遥控 / estop 硬件急停 / app App 停止）'
        )
    else:
        bad = [s for s in stops if s not in STOP_SOURCES]
        if bad:
            problems.append(f"stop_sources 只能是 {' / '.join(STOP_SOURCES)}，不认识 {'、'.join(map(str, bad))}")
        if text_only and "estop" not in stops and "remote" not in stops:
            problems.append("文字模式需要独立的硬件急停（estop）或遥控停止（remote），不能只靠 app")

    # 本体 runtime：写了 name 由启动器起（pip 包），没写就是别的程序在 socket 上说本体契约
    runtime = table("runtime")
    name = runtime.pop("name", "")
    body_socket = str(paths.socket("body"))
    runtime_group = ""
    if name:
        runtime_setup = runtime.pop("setup", "")
        if "package" in runtime:
            runtime.pop("package")
            problems.append("不支持 runtime.package。请先安装本体包，或使用 runtime.socket 连接外部服务")
        filled_by_launcher(runtime, "runtime", ("socket",))
        if "group" in runtime:
            problems.append("runtime.group 只给不由启动器起的 runtime 用：启动器起的跑在 omni-agent 用户下")
        try:
            module = runtime_module(name)
        except ConfigError as e:
            problems.append(str(e))
        else:
            if module is None:
                problems.append(f"没装本体 runtime {name!r}：请安装在入口点组 {RUNTIME_ENTRY_POINTS} 注册该名字的包")
            else:
                out.procs["runtime"] = Proc("runtime", f"本体 runtime（{name}）", module,
                                            {**runtime, "socket": body_socket}, setup=runtime_setup)
    else:
        body_socket = runtime.pop("socket", "") or body_socket
        runtime_group = runtime.pop("group", "")
        if runtime:
            problems.append(
                f"[runtime] 没写 name（不由启动器起）时只认 socket、group，多了 {', '.join(sorted(runtime))}"
            )
        if not isinstance(body_socket, str) or not os.path.isabs(body_socket):
            problems.append(f"runtime.socket 要写绝对路径，现在是 {body_socket!r}")
        if not isinstance(runtime_group, str):
            problems.append("runtime.group 要写组名")
            runtime_group = ""
        if runtime_group and not group_exists(runtime_group):
            problems.append(f"没有组 {runtime_group}（runtime.group）：runtime 那边要先建好这个组")
        warnings.append(f"本体 runtime 不由启动器起（[runtime] 没写 name）：要有别的程序在 {body_socket} 说本体契约")

    selected = plugins.select(cfg, problems)
    out.providers = {kind: plugin.name for kind, plugin in selected.items()}

    for kind, plugin in selected.items():
        if plugin.group and not group_exists(plugin.group):
            problems.append(f"没有组 {plugin.group}（plugins.{kind}.group）：提供服务的一方要先建好这个组")

    voice = selected.get("voice")
    if text_only:
        if voice:
            problems.append("文字模式不能同时配置 [plugins.voice]")
        if table("robot").get("wake_word"):
            problems.append("文字模式没有语音唤醒，请去掉 robot.wake_word")
        warnings.append("文字模式没有唤醒即停。请实测独立停止装置，使用 omni-agent chat 连接，/stop 叫停")
    elif not voice:
        problems.append('语音模式要能唤醒即停（ADR-0004），需要配置 [plugins.voice]。'
                        '仅文字交互请显式写 interaction = "text"')
    core = table("core")
    fast = core.get("fast", {})
    if isinstance(fast, dict) and "judge_socket" in fast:
        problems.append("core.fast.judge_socket 不要写：判断服务写在 [plugins.judge]")
    judge = selected.get("judge")
    if judge:
        judge_socket = judge.socket or str(paths.socket("judge"))
        if judge.module:
            args = ["--socket", judge_socket, *judge.args]
            out.procs["judge"] = Proc("judge", f"判断服务（{judge.name.upper()}）", judge.module, None, args,
                                      checkable=False)
        else:
            warnings.append(f"判断服务不由启动器起：要有别的程序在 {judge_socket} 说判断服务契约")
        if isinstance(fast, dict):
            core["fast"] = {**fast, "judge_socket": judge_socket}

    # brain-core
    filled_by_launcher(core, "core", ("body_socket", "planner_socket", "voice_socket", "text_socket",
                                      "voice_require_controller", "state_dir"))
    core.update(body_socket=body_socket, planner_socket=str(paths.socket("planner")),
                voice_socket=voice.socket if voice else "", state_dir=str(paths.state / "core"))
    if text_only:
        core["text_socket"] = str(paths.socket("text"))
        if core["text_socket"] in (body_socket, judge and judge.socket):
            problems.append("本体或判断服务不能占用文字控制套接字 " + core["text_socket"])
    # 外部服务套接字的附加组只加到核心进程。
    groups = list(dict.fromkeys(g for g in (voice and voice.group, runtime_group, judge and judge.group) if g))
    for group in groups:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*\$?", group):
            problems.append(f"无效的服务组名 {group!r}")
    out.procs["core"] = Proc("core", "brain-core", "robot_brain.core", core, groups=groups)

    # brain-planner：写了 [planner.model] 才起
    planner = table("planner")
    if "model" in planner:
        filled_by_launcher(planner, "planner", ("socket", "state_dir", "text_only"))
        if text_only:
            planner["text_only"] = True
        out.procs["planner"] = Proc("planner", "brain-planner（慢脑）", "robot_brain.planner",
                                    {"robot": cfg.get("robot", {}), **planner,
                                     "socket": str(paths.socket("planner")), "state_dir": str(paths.state / "planner")},
                                    secrets=True)
    else:
        warnings.append("没配慢脑（[planner.model]）：快脑认不出的话只说固定应答")

    out.procs = {n: out.procs[n] for n in ORDER if n in out.procs}
    return out


def check_key(cfg: dict[str, Any], paths: Paths, *, service: bool = False) -> tuple[str, str]:
    """慢脑的模型 key 填了没有：设备上在 secrets.env，开发机在环境变量（.env）。返回 (不通过的原因, 提醒)。

    不放进 plan()：brain-core 用 omni-agent 用户 run 时读不了 secrets.env，也用不着 key。
    """
    planner = cfg.get("planner")
    model = planner.get("model") if isinstance(planner, dict) else None
    if not isinstance(model, dict):
        return "", ""
    env = model.get("api_key_env", "LLM_API_KEY")
    if not isinstance(env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        return "planner.model.api_key_env 要写环境变量名", ""
    if not service and os.environ.get(env):
        return "", ""
    try:
        if service:
            info = paths.secrets.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                    or (paths.root == Path("/") and info.st_uid != 0)):
                return f"{paths.secrets} 应为 root 所有的普通文件，权限 0600", ""
        if read_env(paths.secrets).get(env):
            return "", ""
    except FileNotFoundError:
        pass
    except OSError:
        if service:
            return f"读不了 {paths.secrets}，无法确认服务所需的密钥", ""
        return "", f"读不了 {paths.secrets}（要 root），没查模型的 key {env}"
    return f"慢脑的模型 key 没填：在 {paths.secrets} 写 {env}=…", ""
