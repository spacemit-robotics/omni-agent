"""规则拦截（ADR-0004 快脑第 2 条）：多步、条件、时间、转述，命中就交慢脑。

留在这里的是判断服务表达不了的东西：一句话里有几步、要等到什么时候、满足什么条件再做。
这些用规则是确定性的，不花时间；拦掉的代价是交慢脑变慢，不会做错。

否定和犹豫（别、不要、先别、等一下）在接了判断服务之后不在这里拦（`judge=True`）：
"别动""不要走过去""先别往前走"交给判断服务在"做哪个动作"和"停下"之间挑，那里看得懂上下文，
规则只认子串反而会错。没接判断服务时（`judge=False`）照旧拦下交慢脑，因为语法分不清否定。

问句单独说：在问"你会不会""能不能"不是让现在做；但"麻烦你往前走一点好吗""能不能帮我转个身"
带请求的说法（麻烦、请、帮我、给我）是祈使，照收。用户明说"我只是问问"一律当问句。
问句留在规则里：它不依赖任何模型就是准的，不值得为它多等一次推理。

转述和描述：说的是别人、已经发生的事或者看到的东西（"我刚才坐下了""他说要往后退""视频里那只狗
在挥手""前面路口右转就到了"），句子里有动作词，但不是让机器人做。叫停的话不在这条里拦：
"刚才那样不对，停下"要马上停，误停的代价比漏停小。

标准词表以外的动作（跳、空翻、倒立、比心……，补充 2026-11-12）：语法只认标准能力（ADR-0005），这些词它不认得，
却认得同一句里的"向前""转"——"向前跳一下"成了往前走，"转个跟头"成了转身。机器人会不会做由能力目录说了算，
目录在慢脑那里：这类句子一律交慢脑，它找得到就提（有风险的由系统先问用户），找不到照实说不会。
这些词随机器人变（各家的非标准动作不一样），不写在这里：由 deploy 的 `[core.fast] beyond` 给，没给就没有这条。

返回命中的规则名和原因，没命中返回 None。
"""

from __future__ import annotations

import re

_NEGATE = ("不要", "不用", "不必", "别", "先别", "没必要", "不许", "不准", "甭")
_HESITATE = ("等一下", "等一会", "等会儿", "等一等", "过一会", "过会儿", "稍等", "先不", "再说", "待会", "待会儿")
_MULTI = ("然后", "接着", "之后", "随后", "再然后", "最后", "顺便")
_CONDITION = ("如果", "要是", "假如", "万一", "的话", "一旦", "假若")
_TIME = ("的时候", "以后", "之后", "分钟后", "秒后", "小时后", "一会儿", "过几天", "明天", "后天", "今晚")
# "等我说开始你再往前走"：等某件事之后再做，是条件。"等一下再"是犹豫，不在这里
_DEFER = re.compile(r"等(?:我|你|他|她|到).{0,12}?再")

# 转述和描述。主语不是机器人："我 / 他 / 她 / 它"开头、整句没有"你"
_NARRATE_SUBJECT = re.compile(r"^(?:我|他|她|它)(?!们)")
_NARRATE = re.compile(
    r"(?:他|她|它|别人|有人|人家)们?(?:刚才|刚刚|刚)?(?:说|讲)"   # 别人说的
    r"|刚才|刚刚|昨天|上次|已经"                                  # 已经发生的
    r"|的样子|(?:视频|照片|图片|电视|书)里|就到了|路口"            # 描述看到的、指路
    r"|在(?:挥|走|跑|坐|趴|站|转|退|跳)")                          # 别人正在做（"那只狗在挥手"）

# 问会不会 / 能不能。有请求说法时不算问句（"能不能帮我转个身"）
_CAPABILITY_Q = re.compile(r"你会|你能不能|能不能|可不可以|可以吗|会不会|是不是|行不行|好不好")
_POLITE = re.compile(r"麻烦|请|帮我|给我|辛苦|劳驾")
_HEDGE = re.compile(r"问问|只是问|随便问|问一下而已")
# 事情、时间、名字这类：无论如何不是在让机器人现在动
_WH_Q = re.compile(r"为什么|是什么|怎么办|叫什么|几点|多少个|怎么样|谁|哪|什么")

_MULTI_SPLIT = re.compile(r"先.{0,20}?再|先.{0,20}?然后")


def intercept(text: str, *, judge: bool = False, stop: bool = False,
              beyond: tuple[str, ...] = ()) -> tuple[str, str] | None:
    """命中就交慢脑，返回 (规则, 说明)；没命中返回 None。text 是规范化以后的。

    beyond 是这台机器人标准词表以外的动作词（deploy 的 `[core.fast] beyond`）。宁可多收：收错了只是这句交慢脑、
    慢一点。

    judge=True 表示接了判断服务：否定和犹豫不在这里拦，交给它在动作和"停"之间挑。
    stop=True 表示这句话本身就是叫停（`grammar.is_stop`）：否定词不拦它（"别动"是停，不是"现在别做"），
    转述也不拦它（"刚才那样不对，停下"）。

    顺序有讲究：明说只是问问的一定是问；没接判断服务时否定优先于问（"不用转身吗"还是不要动）；
    请求说法（请、麻烦、帮我）压过问句的形式。
    """
    if _HEDGE.search(text):
        return "question", "用户明说只是问问"
    if not judge:
        if not stop:  # 叫停的否定词不拦（"别动"是马上停，"先不要动"还是不马上做）
            for word in _NEGATE:
                if word in text:
                    return "negate", f"有否定或禁止的说法「{word}」"
        for word in _HESITATE:
            if word in text:
                return "hesitate", f"有犹豫或延缓的说法「{word}」"
    if _MULTI_SPLIT.search(text) or sum(text.count(w) for w in _MULTI):
        return "multi", "一句话里有几步动作，交慢脑编排"
    for word in _CONDITION:
        if word in text:
            return "condition", f"有条件说法「{word}」，不是现在就做"
    if _DEFER.search(text):
        return "condition", "有条件说法「等…再」，不是现在就做"
    for word in _TIME:
        if word in text:
            return "time", f"有时间说法「{word}」，不是现在就做"
    if not stop and ((_NARRATE_SUBJECT.search(text) and "你" not in text) or _NARRATE.search(text)):
        return "narrate", "在说别人、已经发生的事或者看到的东西，不是让机器人做"
    polite = bool(_POLITE.search(text))
    if _CAPABILITY_Q.search(text) and not polite:
        return "question", "在问会不会 / 能不能，不是让现在做"
    if not polite and text.endswith(("吗", "？", "?")):
        return "question", "是问句，不是让现在做"
    if _WH_Q.search(text):
        return "question", "是在问事情，不是让现在做"
    if not stop:   # 叫停不拦（"别跳了，停下"）
        for word in beyond:
            if word in text:
                return "beyond", f"说的是标准词表以外的动作「{word}」，会不会做看能力目录"
    return None
