"""规范化（ADR-0004 快脑第 1 条）：中文数字和单位换成数值。

"左转三十度" → "左转30度"，"退后两米" → "退后2米"，"半米" → "0.5米"，"两步" → "2步"。
不是数值用法的数字（一下、一点、一会儿、一起、一直）后面不跟单位，不动。

只认快脑用得到的三个单位：长度（米 / 厘米 / 公分）、角度（度）、步数（步）。
"步"换算成距离要用能力描述符的默认值，不在这一步做。
"""

from __future__ import annotations

import re

_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_TENS = {"十": 10, "百": 100}

_NUM = r"[0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十百点半]+"
_UNIT = r"厘米|公分|米|度|步"
_PAIR = re.compile(f"({_NUM})\\s*({_UNIT})")

_FULLWIDTH = str.maketrans("０１２３４５６７８９．", "0123456789.")


def parse_number(token: str) -> float | None:
    """一个数字串：阿拉伯数字或中文数字（含"半"、"点"小数）。认不出返回 None。"""
    if not token:
        return None
    if token == "半":
        return 0.5
    try:
        return float(token)
    except ValueError:
        pass
    whole, dot, frac = token.partition("点") if "点" in token else (token, "", "")
    value = _parse_cn_int(whole)
    if value is None:
        return None
    if not dot:
        return float(value)
    if not frac or any(ch not in _DIGITS for ch in frac):
        return None
    return value + float("0." + "".join(str(_DIGITS[ch]) for ch in frac))


def _parse_cn_int(token: str) -> int | None:
    if not token:
        return None
    total, num = 0, None
    for ch in token:
        if ch in _DIGITS:
            if num is not None:  # 连着的两个数字（"一二"）不是数
                return None
            num = _DIGITS[ch]
        elif ch in _TENS:
            total += (1 if num is None else num) * _TENS[ch]
            num = None
        else:
            return None
    return total + (num or 0)


def _replace(m: re.Match[str]) -> str:
    value = parse_number(m.group(1))
    return m.group(0) if value is None else f"{value:g}{m.group(2)}"


def normalize(text: str) -> str:
    """句子里的中文数字带单位换成数值，其余原样。"""
    return _PAIR.sub(_replace, text.translate(_FULLWIDTH))
