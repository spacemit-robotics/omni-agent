"""模型看到的 5 个工具：定义固定不变（保住前缀缓存），全部转发给核心。见 ADR-0007 第 4 条。"""

from __future__ import annotations

import json
from typing import Any

MAX_STEPS = 6  # 一次 propose 最多几步（初值，回放实测后调）

_STEP = {
    "type": "object",
    "properties": {
        "capability_id": {"type": "string", "description": "能力目录里的 id，例如 body:move_relative"},
        "args": {"type": "object", "description": "能力参数"},
        "announce": {"type": "string", "description": "开始这一步时说给用户听的一句短话，例如「先左转」"},
        "look": {
            "type": "boolean",
            "description": "写 true：这一步做成以后系统马上取默认视角的画面，附在这一步的"
            "「动作结束」通知里。到一个地方就是为了看一眼时用：不用再 query eyes，"
            "后面还有步骤的话机器人接着做、不停下来等你",
        },
        "look_near": {
            "type": "string",
            "description": "写一个地名：这一步的路上进入 eyes.look_near_m 范围时，系统取默认视角的画面，"
            "机器人不停、不拐过去，画面附在这一步的「动作结束」通知里。"
            "只是路过顺便看一眼时用（不要为了看一眼专门去那个地名停一下）",
        },
    },
    "required": ["capability_id", "args"],
}

_PROPOSE = {
    "name": "propose",
    "description": (
        "申请让机器人按顺序做一步或几步。能力目录在最近的状态快照里，capability_id 用目录里的 id，args "
        "按它的参数结构填。"
        "后一步不依赖前一步结果时一次提交多步（例如先转身、再走、再坐下）；要看了结果再决定下一步的只提交一步。"
        "立即返回：已提交（每步一个动作 key）、需要用户确认、或被拒绝及原因。"
        "系统按顺序执行，某一步没成功就不做后面的；整段做完或中途停下时才通知你，期间不用查询，也不要再提会动的动作。"
        "每步的 announce 在开始这一步时说给用户听；某一步写了 look: true 的，做成后看到的画面随它的通知一起来。"
        "长动作可以设 review_after_s，到时收到一次进度通知，动作照常继续。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "items": _STEP,
                "minItems": 1,
                "maxItems": MAX_STEPS,
                "description": "按顺序执行的步骤",
            },
            "review_after_s": {"type": "number", "description": "可选：动作还在执行时，多少秒后通知一次进度"},
        },
        "required": ["steps"],
    },
}

_QUERY = {
    "name": "query",
    "description": (
        "查询，不会让机器人动。kind=memory 查记忆：做过的动作、任务结果、听到和说过的话"
        "（args 可带 minutes 最近几分钟、since/until 时间（RFC 3339）、task_id、"
        "kinds 取 heard/said/task/action/seen、keywords、limit，默认最新 20 条；seen 是看到的，画面也附上）；"
        "kind=eyes 看一眼：拍一张，画面附在结果里，由你自己看（args 可带 view 视角、"
        "不写用 eyes.default_view，question 你想看什么）；"
        "kind=action 查一个动作的当前状态（args 带 action_key）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["memory", "eyes", "action"]},
            "args": {"type": "object"},
        },
        "required": ["kind", "args"],
    },
}

_TRIGGER = {
    "name": "trigger",
    "description": (
        "设一个条件任务：条件到了（时间到、到了某地、看到人、某能力完成等）由系统执行 actions，不需要你在线。"
        "actions 里每项是 {capability_id, args}。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "condition": {"type": "object"},
            "actions": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["condition", "actions"],
    },
}

_ASK = {
    "name": "ask",
    "description": "问用户一个问题并等回答，回答会以通知送来。用于缺信息的时候；"
    "动作要不要用户确认由系统决定，不用你问。",
    "parameters": {
        "type": "object",
        "properties": {"question": {"type": "string"}},
        "required": ["question"],
    },
}

_DONE = {
    "name": "done",
    "description": (
        "结束这一轮任务。outcome 是 succeeded / failed / abandoned，steps 列出所依据的动作 key。"
        "做过动作的任务必须调用，而且要等所依据的动作都收到「动作结束」通知之后；系统会核对动作结果，不符时拒绝并说明原因。"
        "被接受后 reply 会说给用户听；summary 只给系统记录，用户听不到。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": ["succeeded", "failed", "abandoned"]},
            "steps": {"type": "array", "items": {"type": "string"}},
            "reply": {
                "type": "string",
                "description": "说给用户听的一句口语：做到了就说做到了，没做到说原因和接下来可以怎么办",
            },
            "summary": {"type": "string", "description": "给系统记录的结论，用户听不到"},
            "resume": {
                "type": "boolean",
                "description": "快照里有挂起的任务（state 是 suspended），而用户这句话只是让它接着做、"
                "或者是给它加一个要求（例如「找到了通知我」）时写 true：系统说完 reply "
                "就接着做挂起的任务，不再问用户要不要接着做",
            },
        },
        "required": ["outcome", "steps", "reply"],
    },
}

SPECS: tuple[dict[str, Any], ...] = (_PROPOSE, _QUERY, _TRIGGER, _ASK, _DONE)
NAMES = frozenset(s["name"] for s in SPECS)


def openai_tools() -> list[dict[str, Any]]:
    """Chat Completions 的 tools 字段。顺序固定。"""
    return [{"type": "function", "function": spec} for spec in SPECS]


_TYPES = {"string": str, "number": (int, float), "object": dict, "array": list, "boolean": bool}


def parse_args(name: str, raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析并校验参数。返回 (参数, None) 或 (None, 给模型看的错误)。

    只留定义里有的参数：多余的字段丢掉，免得和协议字段（task_id、plan_id、call_id）混在一起。"""
    if name not in NAMES:
        return None, f"没有工具 {name}，可用的是 {', '.join(sorted(NAMES))}"
    try:
        args = json.loads(raw or "{}")
    except ValueError as e:
        return None, f"参数不是合法 JSON：{e}"
    if not isinstance(args, dict):
        return None, "参数必须是 JSON 对象"
    schema = next(s for s in SPECS if s["name"] == name)["parameters"]
    for key in schema["required"]:
        if key not in args:
            return None, f"缺少参数 {key}"
    for key, prop in schema["properties"].items():
        if key not in args:
            continue
        want = _TYPES[prop["type"]]
        if (isinstance(args[key], bool) and want is not bool) or not isinstance(args[key], want):
            return None, f"参数 {key} 应该是 {prop['type']}"
        if "enum" in prop and args[key] not in prop["enum"]:
            return None, f"参数 {key} 只能是 {'/'.join(prop['enum'])}"
    args = {k: v for k, v in args.items() if k in schema["properties"]}
    if name == "propose":
        steps, err = _parse_steps(args["steps"])
        if err:
            return None, err
        args["steps"] = steps
    return args, None


def _parse_steps(steps: list[Any]) -> tuple[list[dict[str, Any]], str | None]:
    if not 1 <= len(steps) <= MAX_STEPS:
        return [], f"steps 要有 1 到 {MAX_STEPS} 步"
    out = []
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            return [], f"第 {i} 步应该是对象"
        if not isinstance(step.get("capability_id"), str) or not step["capability_id"]:
            return [], f"第 {i} 步缺少 capability_id"
        if not isinstance(step.get("args"), dict):
            return [], f"第 {i} 步的 args 应该是对象"
        if "announce" in step and not isinstance(step["announce"], str):
            return [], f"第 {i} 步的 announce 应该是文字"
        if "look" in step and not isinstance(step["look"], bool):
            return [], f"第 {i} 步的 look 应该是 true 或 false"
        if "look_near" in step and not (isinstance(step["look_near"], str) and step["look_near"].strip()):
            return [], f"第 {i} 步的 look_near 应该是一个地名"
        out.append({k: step[k] for k in ("capability_id", "args", "announce", "look", "look_near") if k in step})
    return out, None


def call_key(name: str, args: dict[str, Any]) -> str:
    """判断重复调用用：工具名 + 规范化参数。"""
    return name + ":" + json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
