"""Omni Agent 启动器。wheel 用于前台进程，deb 提供 systemd 单元。"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from omni_agent import units
from omni_agent.config import (ORDER, PACKAGE, USER, ConfigError, Paths, Plan, check_key,
                                load, plan, read_env)

SOCKETS = {"runtime": "body", "judge": "judge", "planner": "planner"}  # 进程 → 它提供的套接字


class Host:
    """碰系统的操作（systemctl、改属主）；测试换成只记录的版本。"""

    def run(self, argv: list[str]) -> None:
        subprocess.run(argv, check=True)

    def output(self, argv: list[str]) -> str:
        try:
            return subprocess.run(argv, capture_output=True, text=True).stdout
        except FileNotFoundError:
            return ""

    def chown(self, path: Path, user: str, group: str) -> None:
        shutil.chown(path, user, group)

    def services_stopped(self, paths: Paths, names: list[str]) -> bool:
        if paths.root != Path("/") or not Path("/run/systemd/system").is_dir():
            return True  # 离线根目录没有运行中的 systemd
        states = self.output(["systemctl", "is-active", *names]).splitlines()
        return len(states) == len(names) and all(s in ("inactive", "failed") for s in states)


def version() -> str:
    try:
        return metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        return "开发版"


def say(text: str = "") -> None:
    print(text, flush=True)


def fail(text: str) -> int:
    print(text, file=sys.stderr, flush=True)
    return 1


# ---- check / run ----

def check(paths: Paths, site: Path, python: str, show: bool = False, *, service: bool = False) -> Plan | None:
    """跨进程的校验 + 把各进程那份 JSON 交给它自己的 --check。通过返回 Plan，不通过返回 None。"""
    try:
        cfg, template = load(site)
    except ConfigError as e:
        fail(f"不通过：{e}")
        return None
    p = plan(cfg, paths)
    problems = list(p.problems)
    key_problem, key_warning = check_key(cfg, paths, service=service)
    if key_problem:
        problems.append(key_problem)
    if key_warning:
        p.warnings.append(key_warning)
    say(f"本机配置 {site}" + (f"（模板 {template}）" if template else ""))
    if p.providers:
        say("已选插件：" + "、".join(f"{k}={v}" for k, v in p.providers.items()))
    say("要起的进程：" + "、".join(p.procs))
    with tempfile.TemporaryDirectory() as tmp:
        for proc in p.procs.values():
            if show:
                say(f"[{proc.name}] " + (json.dumps(proc.config, ensure_ascii=False, indent=2)
                                         if proc.config is not None else " ".join(proc.args)))
            if not proc.checkable:
                say(f"  {proc.name}：只检查了配置，未加载模型或连接服务")
                continue
            path = Path(tmp) / f"{proc.name}.json"
            path.write_text(json.dumps(proc.config, ensure_ascii=False), encoding="utf-8")
            try:
                r = subprocess.run(proc.command(python, path, check=True), capture_output=True, text=True,
                                   timeout=120)
            except (OSError, subprocess.TimeoutExpired) as e:
                problems.append(f"{proc.name} 的 --check 没跑成：{e}")
                continue
            lines = (r.stdout + r.stderr).strip().splitlines()
            last = lines[-1] if lines else ""
            if r.returncode:
                detail = "\n".join(lines) or f"--check 退出码 {r.returncode}"
                problems.append(f"{proc.name}：{detail}")
            else:
                say(f"  {proc.name}：{last or '通过'}")
    for warning in p.warnings:
        say(f"注意：{warning}")
    if problems:
        fail("不通过：\n" + "\n".join(f"  - {x}" for x in problems))
        return None
    say("通过")
    return p


def run(paths: Paths, site: Path, name: str, python: str) -> int:
    """生成这个进程的 JSON，然后把自己换成它（exec）：systemd 看到的就是这个进程。"""
    try:
        cfg, _ = load(site)
    except ConfigError as e:
        return fail(f"不启动：{e}")
    p = plan(cfg, paths)
    if p.problems:
        return fail(
            "启动前校验不通过，不启动（omni-agent check 看详情）：\n" + "\n".join(f"  - {x}" for x in p.problems)
        )
    proc = p.procs.get(name)
    if proc is None:
        return fail(f"{name} 在这台机器上没开；开着的：{'、'.join(p.procs)}")
    path = None
    if proc.config is not None:
        paths.run.mkdir(parents=True, exist_ok=True)
        path = paths.run / f"{name}.json"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(proc.config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    argv = proc.command(python, path)
    os.execv(argv[0], argv)
    return 0  # 不会到这里


def chat(paths: Paths) -> int:
    """只连本机运行中的文字核心。持续收回复，终端退出时关闭连接让核心取消任务。"""
    path = paths.socket("text")
    try:
        with socket.socket(socket.AF_UNIX) as conn, selectors.SelectSelector() as events:
            conn.settimeout(3)
            conn.connect(str(path))
            with conn.makefile("rb", buffering=0) as stream:
                greeting = stream.readline(512).decode("utf-8", "replace").strip()
            if not greeting.startswith("OK "):
                return fail(greeting or "文字控制连接已关闭")
            conn.settimeout(None)
            say(greeting[3:])
            events.register(conn, selectors.EVENT_READ)
            events.register(sys.stdin, selectors.EVENT_READ)
            while True:
                for event, _ in events.select():
                    if event.fileobj is conn:
                        data = conn.recv(4096)
                        if not data:
                            return 0
                        # 模型和本体的回复只能显示为文本，不能给终端发控制序列。
                        sys.stdout.buffer.write(data.translate(None, b"\x1b\x07\x08\r"))
                        sys.stdout.buffer.flush()
                    elif data := os.read(event.fd, 4096):
                        conn.sendall(data)
                    else:
                        return 0
    except KeyboardInterrupt:
        return 130
    except OSError as e:
        return fail(f'无法使用 {path}，请检查核心已按 interaction = "text" 启动并使用同一用户连接。{e}')


# ---- application config and deb services ----

def incoming_config(paths: Paths, source: Path | None) -> bytes | None:
    """只导入一次。升级和重装保留现场副本。"""
    if source is None:
        return None
    try:
        data = source.read_bytes()
        if not paths.site.exists():
            return data
        if paths.site.read_bytes() != data:
            raise ConfigError(f"{paths.site} 已存在且内容不同，未覆盖。请先合并现场配置")
    except OSError as e:
        raise ConfigError(f"无法读取应用或现场配置：{e}") from e
    return None


def import_config(paths: Paths, host: Host, python: str, data: bytes) -> Plan | None:
    """校验拟导入的配置，成功后以硬链接原子发布。"""
    with tempfile.TemporaryDirectory(dir=paths.etc) as tmp:
        staged = Path(tmp) / paths.site.name
        staged.write_bytes(data)
        p = check(paths, staged, python, service=True)
        if p is None:
            return None
        host.chown(staged, "root", USER)
        staged.chmod(0o640)
        try:
            os.link(staged, paths.site)
        except FileExistsError:
            fail(f"{paths.site} 已存在，未覆盖")
            return None
    return p


def has_deb(paths: Paths) -> bool:
    return (paths.vendor_units / units.TARGET).is_file()


def enable(paths: Paths, host: Host, python: str, source: Path | None) -> int:
    """显式启用 deb 自带的单元。只改下次启动的选择，不操作运行中的机器人。"""
    services = [units.unit_name(name) for name in ORDER]
    names = [units.TARGET, *services]
    if not all((paths.vendor_units / name).is_file() for name in names):
        return fail(f"enable 需要先安装 {PACKAGE} 的 deb")
    for path in (paths.command, *(paths.units / name for name in names)):
        if path.is_symlink() or path.exists():
            return fail(f"{path} 会覆盖 deb 提供的命令或单元，请先核对旧安装和本机覆盖配置")
    ctl = ["systemctl"]
    if paths.root != Path("/"):
        ctl += ["--root", str(paths.root)]
    if not host.services_stopped(paths, names):
        return fail("无法确认全部服务已停止，请在设备停稳且服务停止后再启用")
    try:
        incoming = incoming_config(paths, source)
        p = (check(paths, paths.site, python, service=True) if incoming is None
             else import_config(paths, host, python, incoming))
        if p is None:
            return fail("配置不通过，未启用服务")
        # 只给核心附加访问外部套接字的组，避免给判断服务、慢脑或本体扩权。
        dropin = paths.units / "omni-agent-core.service.d/50-omni-agent-groups.conf"
        groups = p.procs["core"].groups
        if groups:
            dropin.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dropin.parent) as tmp:
                staged = Path(tmp) / dropin.name
                staged.write_text("[Service]\nSupplementaryGroups=" + " ".join(groups) + "\n", encoding="utf-8")
                staged.chmod(0o644)
                os.replace(staged, dropin)
        else:
            dropin.unlink(missing_ok=True)
        selected = [units.unit_name(name) for name in p.procs]
        wants = paths.units / (units.TARGET + ".wants")
        stale = [name for name in services if name not in selected and (wants / name).is_symlink()]
        if stale:
            host.run([*ctl, "disable", *stale])
        host.run([*ctl, "enable", *selected, units.TARGET])
    except (ConfigError, OSError, subprocess.CalledProcessError) as e:
        return fail(f"启用失败，请检查现场配置和单元状态：{e}")
    say("已启用，未启动。确认现场停止保障后执行 sudo systemctl start omni-agent.target")
    return 0


def describe(path: Path) -> str:
    try:
        st = path.stat()
    except FileNotFoundError:
        return f"{path} 不在"
    except OSError as e:
        return f"{path} 看不了（{e.strerror}）"
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    kind = "套接字" if stat.S_ISSOCK(st.st_mode) else "不是套接字"
    return f"{path} {kind} {owner}:{group} {stat.S_IMODE(st.st_mode):04o}"


def status(paths: Paths, host: Host, site: Path) -> int:
    say(f"omni-agent {version()}" + ("（deb）" if has_deb(paths) else ""))
    try:
        cfg, _ = load(site)
    except ConfigError as e:
        return fail(str(e))
    p = plan(cfg, paths)
    for name, proc in p.procs.items():
        state = host.output(["systemctl", "is-active", units.unit_name(name)]).strip() or "未知"
        sock = f"  {describe(paths.socket(SOCKETS[name]))}" if name in SOCKETS else ""
        say(f"  {units.unit_name(name):30} {state:10}{sock}")
    core = p.procs["core"].config or {}
    if "runtime" not in p.procs:
        say(f"  本体 runtime（不归启动器起）   {describe(Path(core['body_socket']))}")
    judge = (core.get("fast") or {}).get("judge_socket", "")
    if judge and "judge" not in p.procs:
        say(f"  判断服务（不归启动器起）       {describe(Path(judge))}")
    voice = core.get("voice_socket", "")
    if voice:
        say(f"  语音前端                       {describe(Path(voice))}")
    if text_socket := core.get("text_socket"):
        say(f"  文字控制（omni-agent chat）    {describe(Path(text_socket))}")
    if p.problems:
        fail("配置不通过（omni-agent check 看详情）")
    say("日志：journalctl -u 'omni-agent-*' -e")
    return 1 if p.problems else 0


# ---- 入口 ----

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="omni-agent", description="omni-agent 启动器：校验、启用和运行服务")
    parser.add_argument("--version", action="version", version=f"omni-agent {version()}")
    parser.add_argument("--root", type=Path, default=Path("/"),
                        help="开发和测试用：/etc、/run、/var/lib 都放到这个目录下")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="启动前校验")
    c.add_argument("--config", type=Path, help="本机配置，默认 /etc/omni-agent/robot.toml")
    c.add_argument("--show", action="store_true", help="打印拆给各进程的配置")
    e = sub.add_parser("enable", help="deb 安装后校验并启用所选服务，不启动（root）")
    e.add_argument("--config", type=Path, help="首次导入受信任的应用 TOML，不覆盖已有的 robot.toml")
    r = sub.add_parser("run", help="运行一个进程（systemd 单元里用）")
    r.add_argument("proc", choices=ORDER)
    r.add_argument("--config", type=Path, help="本机配置，默认 /etc/omni-agent/robot.toml")
    sub.add_parser("status", help="版本、服务和套接字的状态")
    sub.add_parser("chat", help="连接本机文字核心，/stop 叫停，/quit 退出并取消任务")
    k = sub.add_parser("conformance", help="对一个提供方跑契约的一致性用例（给 runtime、判断服务的作者自测）")
    k.add_argument("contract", choices=("body", "judge"), help="哪份契约：body（本体 runtime）、judge（判断服务）")
    k.add_argument("--profile", type=Path, required=True, help="测试配置（TOML），写法见 deploy/README.md")
    k.add_argument("--strict", action="store_true", help="严格核对 [expect] 的总数、跳过和不适用编号")
    k.add_argument("--only", default="", help="只跑这些用例，逗号分隔，可用通配：BC-7,SC-*、JG-*")
    k.add_argument("--json", type=Path, help="结果另存一份 JSON")
    k.add_argument("--log-dir", type=Path, help="被测进程的输出放哪；默认临时目录")
    args = parser.parse_args(argv)

    if args.cmd == "enable":
        args.root = args.root.resolve()
    paths = Paths(args.root)
    site = getattr(args, "config", None) or paths.site
    if args.cmd in ("check", "run") and Path(".env").is_file():  # 开发机的密钥（ADR-0006 补充 2026-10-20）
        for key, value in read_env(Path(".env")).items():
            os.environ.setdefault(key, value)
    if args.cmd == "enable" and args.root == Path("/") and os.geteuid() != 0:
        return fail(f"{args.cmd} 要用 root 跑：sudo omni-agent {args.cmd} …")
    if args.cmd == "conformance":
        from omni_agent import conformance  # 要 jsonschema，只在这里用
        return conformance.main(args)
    if args.cmd in ("check", "status"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # omni-agent status | head 不报 BrokenPipeError
    host = Host()
    if args.cmd == "check":
        return 0 if check(paths, site, sys.executable, args.show) else 1
    if args.cmd == "run":
        return run(paths, site, args.proc, sys.executable)
    if args.cmd == "chat":
        return chat(paths)
    if args.cmd == "enable":
        return enable(paths, host, sys.executable, args.config)
    return status(paths, host, site)


if __name__ == "__main__":
    sys.exit(main())
