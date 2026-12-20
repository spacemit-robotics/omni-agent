"""指令语法（ADR-0004 快脑第 3 条）：把一句话对应到标准能力词表（本体契约）和参数。

只认标准能力（ADR-0005：快脑的语法只对标准能力）。判断服务说契约外的话不算。

- 转身 / 掉头是 180°，转一圈是 360°。
- 方向说法按 ADR-0004 补充消歧：有"转"或单位是度 → `motion.rotate_relative`；"平移 / 横移 / 侧移 / 挪 / 靠" →
  `motion.move_relative` 的 left / right；"往左 / 往右走 + 距离"拆成转 90° 再 forward；没动词也没单位的交慢脑。
- 参数只从句子里的数值和单位抽（"1.5米"、"30度"、"半米"），抽不到就由能力描述符的默认值补（check_args）。
- 语法认出来的都是明确的祈使句；问句、否定、多步由 rules.py 先拦，走到这里的不再判语气。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_DIST = re.compile(r"(\d+(?:\.\d+)?)\s*(厘米|公分|米)")
_ANGLE = re.compile(r"(\d+(?:\.\d+)?)\s*度")

_TURN_AROUND = re.compile(r"转身|转个身|向后转|掉头|转过去")
_TURN_CIRCLE = re.compile(r"转一圈(?!看)|转个圈|转圈")  # "转一圈看看"是环顾，见 _LOOK
_ROTATE = re.compile(r"(?:向|往)(左|右)(?:边)?\s*转|(?:向|往)?(左|右)\s*转|转\s*(?:向|往)?(左|右)(?:边)?")
_SHIFT = re.compile(r"(?:向|往)?(左|右)(?:边)?\s*(?:平移|横移|侧移|挪|靠)|(?:平移|横移|侧移)\s*(?:向|往)?(左|右)")
_WALK_SIDE = re.compile(r"(?:向|往)(左|右)(?:边)?\s*走")
_FORWARD = re.compile(r"往前|向前|朝前|前进|直走|走吧|走过去|往前挪")
_BACKWARD = re.compile(r"后退|往后(?:退|走)?|退后|倒退|往回走")
_STAND = re.compile(r"站起来|站起身|起立|起来|站立")
_SIT = re.compile(r"坐下|坐好|坐下来|坐一会")  # "蹲下"不是坐也不是趴：标准词表里没有，交慢脑
_LIE = re.compile(r"趴下|趴着|卧倒|趴一会|躺下|躺着")
_WAVE = re.compile(r"打招呼|打个招呼|招呼|挥挥手|挥手|招手|挥一挥手|致意")
_LOOK = re.compile(r"环顾|看看周围|四处看看|四处看看|转一圈看看|看看四周")
_GOTO = re.compile(r"^(?:去|到)\s*(\S+?)(?:去|看看|一下)?$")
# "到我这边来""来我这儿"说的是人不是地点：没有地名能力，交慢脑
_NOT_PLACE = re.compile(r"我|你|他|她|这儿|那儿|这边|那边|这里|那里|前面|后面|跟前")

_DEFAULT_TURN = 90.0
_TURN_AROUND_DEG = 180.0
_TURN_CIRCLE_DEG = 360.0


@dataclass(frozen=True)
class Want:
    """一句话对应到的标准能力。alternatives 是能力目录没有主选时按顺序再试的。"""

    standard_id: str
    args: dict[str, Any] = field(default_factory=dict)
    why: str = ""
    alternatives: tuple["Want", ...] = ()


def _distance(text: str) -> float | None:
    m = _DIST.search(text)
    if m is None:
        return None
    value = float(m.group(1))
    return value / 100 if m.group(2) in ("厘米", "公分") else value


def _angle(text: str) -> float | None:
    m = _ANGLE.search(text)
    return float(m.group(1)) if m else None


def _side(text: str) -> str:
    return "left" if "左" in text else "right"


def parse(text: str) -> Want | None:
    """规范化以后的句子 → 一个标准能力。认不出返回 None（交慢脑）。"""
    if _TURN_AROUND.search(text):
        # 转 180° 往哪边转都一样，direction 必填就填顺时针
        return Want("motion.rotate_relative", {"direction": "clockwise", "angle_deg": _TURN_AROUND_DEG}, "转身")
    if _TURN_CIRCLE.search(text):
        # 说了左右照说的转，没说按顺时针
        direction = "counterclockwise" if "左" in text else "clockwise"
        return Want("motion.rotate_relative", {"direction": direction, "angle_deg": _TURN_CIRCLE_DEG}, "转一圈")
    if _ROTATE.search(text):
        side = _side(text)
        args: dict[str, Any] = {"direction": "counterclockwise" if side == "left" else "clockwise"}
        angle = _angle(text)
        if angle is not None:
            args["angle_deg"] = angle
        return Want("motion.rotate_relative", args, f"{'左' if side == 'left' else '右'}转")
    if _SHIFT.search(text):
        side = _side(text)
        args = {"direction": side}
        distance = _distance(text)
        if distance is not None:
            args["distance_m"] = distance
        # 没有横移能力就交慢脑，不改成转向：原地转 90° 不是用户说的"平移"（ADR-0004 方向表）
        return Want("motion.move_relative", args, f"向{'左' if side == 'left' else '右'}横移")
    if _WALK_SIDE.search(text):
        side = _side(text)
        distance = _distance(text)
        if distance is None:
            return None  # "往左走"没说多远：交慢脑或追问
        turn = Want("motion.rotate_relative",
                    {"direction": "counterclockwise" if side == "left" else "clockwise", "angle_deg": _DEFAULT_TURN},
                    "往左 / 往右走：先转 90°")
        walk = Want("motion.move_relative", {"direction": "forward", "distance_m": distance}, "再往前走")
        # 没有转向的机器人改用横移（声明了的话），两样都没有交慢脑（ADR-0004 方向表下面那段）
        return Want("_two_step", {"steps": (turn, walk)}, "往左 / 往右走",
                    alternatives=(Want("motion.move_relative", {"direction": side, "distance_m": distance},
                                       "没有转向，改成横移"),))
    if _BACKWARD.search(text):
        args = {"direction": "backward"}
        distance = _distance(text)
        if distance is not None:
            args["distance_m"] = distance
        return Want("motion.move_relative", args, "后退")
    if _FORWARD.search(text):
        args = {"direction": "forward"}
        distance = _distance(text)
        if distance is not None:
            args["distance_m"] = distance
        return Want("motion.move_relative", args, "往前走")
    if _STAND.search(text):
        return Want("posture.stand", {}, "站起来")
    if _SIT.search(text):
        return Want("posture.sit", {}, "坐下")
    if _LIE.search(text):
        return Want("posture.lie_down", {}, "趴下")
    if _WAVE.search(text):
        return Want("gesture.wave", {}, "打招呼")
    if _LOOK.search(text):
        return Want("perception.look_around", {}, "环顾")
    m = _GOTO.match(text)
    if m and not _NOT_PLACE.search(m.group(1)):
        return Want("motion.navigate_place", {"place": m.group(1)}, "去某个地方")
    return None


# 方向的说法、带单位的数值：听错的句子认不出动作，这两样常常还在（"向右横一两米"）。数值这里比 _DIST 松：
# "一两米""几步"规范化不出数，照样算句子里说了距离
_DIRECTION = re.compile(r"(?:向|往|朝)\s*[左右前后]|[左右]\s*(?:转|移|拐|边|侧)|前进|后退|倒退|退后")
_QUANTITY = re.compile(r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百半几]+)\s*(?:厘米|公分|米|度|步)")


def spatial(text: str) -> tuple[bool, bool]:
    """句子里有没有 (方向的说法, 带单位的数值)。快脑拿它核对判断服务选中的能力收不收这些（ADR-0004 补充
    2026-11-11）。"""
    return _DIRECTION.search(text) is not None, _QUANTITY.search(text) is not None


# 只有独立的停止命令能绕过判断服务。不能用子串判断“不要停”“如果我说停下”。
_DIRECT_STOP = re.compile(
    r"(?:好了|好|行了)?(?:请|麻烦)?(?:你)?(?:赶紧|马上|立刻|快点?)?"
    r"(?:停+|停下(?:来)?|停住|停止|停一下|停一停|站住|定住|(?:别|不要|不许|不准|甭)(?:动|走)|stop)"
    r"(?:了|吧|啦|啊)?", re.IGNORECASE)


def direct_stop(text: str) -> bool:
    return _DIRECT_STOP.fullmatch(re.sub(r"[\s，。,.!！、]+", "", text)) is not None


_STOP = re.compile(r"停(?:下|下来|住|止|一下|一停)?(?![车场电])|站住|(?:别|不要|不许|不准|甭)动(?!作)"
                   r"|别走(?!过来|过去|向前|往前)")


# 让机器人别说了、别再接着听（补充 2026-11-16）。只认整句：这些词夹在别的话里（"他让我闭嘴""安静的地方"）不算
_DISMISS = re.compile(
    r"(?:你|那你|好了|行了|好|行)?(?:就|先)?(?:可以)?"
    r"(?:退下|闭嘴|住口|住嘴|安静(?:一?点|一下|些)?|(?:别|不要|不用)再?(?:说话?|讲话?|吵|聊)|不聊|不说|没事|不用|待命)"
    r"(?:了吧|了|吧|啦)?")
_DISMISS_FILLER = re.compile(r"[\s，。,.!！?？~～、；;：:]")


def is_dismiss(text: str) -> bool:
    """"退下 / 闭嘴 / 安静 / 别说了 / 没事了"这类让机器人别说了、不用再听的整句话。

    说了以后机器人回到等唤醒词的状态（仲裁器补充 2026-11-16）。和叫停不一样：不动正在做的动作。
    """
    return _DISMISS.fullmatch(_DISMISS_FILLER.sub("", text)) is not None


def is_stop(text: str) -> bool:
    """"停下 / 别动 / 站住"这类不让动的话。判断服务没接时靠它确定性停下（ADR-0004 补充 2026-10-23）。

    独立口令在 direct_stop 判断。这里兼顾未接判断服务时的长句。
    """
    return _STOP.search(text) is not None or direct_stop(text)
