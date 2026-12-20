"""brain-planner 进程入口：

    python -m robot_brain.planner --config planner.json           # 运行
    python -m robot_brain.planner --check --config planner.json   # 只校验配置，不启动

配置是启动器从 deploy 的 TOML 生成的 JSON（ADR-0006 第 5 条），字段见 config.py。
启动器的 check 用 --check 校验慢脑那一份（ADR-0006 补充），校验代码和运行时是同一份。
模型的 API key 从环境变量读（ModelConfig.api_key_env），不写进配置文件。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path

from robot_brain.component import serve
from robot_brain.planner import Planner, load_config
from robot_brain.planner.config import validate


def main() -> None:
    parser = argparse.ArgumentParser(prog="brain-planner")
    parser.add_argument("--config", required=True, type=Path, help="启动器生成的 JSON 配置")
    parser.add_argument("--check", action="store_true", help="只校验配置，通过时打印推算出的上下文预算")
    args = parser.parse_args()
    try:
        config = load_config(json.loads(args.config.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise SystemExit(f"慢脑配置不通过：{e}")
    if args.check:
        b = validate(config)
        print(f"慢脑配置通过：上下文预算 软 {b.soft}、硬 {b.hard}、保留 {b.retain}"
              f"（窗口 {config.model.context_window}、输出上限 {config.model.max_output_tokens}）")
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(serve([Planner(config)]))


if __name__ == "__main__":
    main()
