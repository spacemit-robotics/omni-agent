"""给用系统装的软件的进程（例如 apt 装的 ROS）：把系统的 Python 包目录接在虚拟环境后面，再按 python -m 跑模块。

    python -m omni_agent.system_site <模块> [参数...]

apt 装的 ROS 要系统的 numpy 这些（消息的 C 扩展按系统的 numpy 编），虚拟环境默认看不到系统的包；放进 PYTHONPATH
又会排到虚拟环境前面。这里接在最后：虚拟环境里有的仍用虚拟环境的。启动器给写了 setup 的进程套上这一层。
"""

from __future__ import annotations

import os
import runpy
import site
import sys


def system_dirs() -> list[str]:
    """系统 Python 的包目录（Debian 是 /usr/lib/python3/dist-packages 这些），去掉不存在的和已经在 sys.path 里的。"""
    return [d for d in site.getsitepackages([sys.base_prefix]) if os.path.isdir(d) and d not in sys.path]


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("用法：python -m omni_agent.system_site <模块> [参数...]")
    for d in system_dirs():
        site.addsitedir(d)
    module = sys.argv[1]
    sys.argv = sys.argv[1:]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
