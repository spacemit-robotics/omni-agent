"""快脑：规范化、规则拦截、语法抽数值，可选接判断服务（contracts/judge，例如 Intent）。

一句话的处理顺序：

1. 规范化：中文数字和单位换成数值（"左转三十度" → "左转30度"）。
2. 整句明确叫停就直接停。其余先做规则拦截：多步、条件、时间、问句、转述 → 交慢脑。这些判断服务表达不了，规则是确定性的。
3. 接了判断服务：问它"做什么"，选项是白名单里快脑能执行的加"停下"和"以上都不是"。
   语法已经认出是白名单外的事（去某个地方、两步里有一步不在白名单）就不问，直接交慢脑。
   - 选中哪个能力就执行哪个，语法只负责从句子里抽数值；句子里有方向或带单位的数值、选中的能力却不收，
     交慢脑；
   - 答"停下"就停；
   - 答"以上都不是"就交慢脑；
   - 没有答案（没接、超时、忙、没就绪）退回语法，语法认不出就交慢脑。
4. 没接判断服务：语法认标准能力，加一条叫停（"停下 / 别动 / 站住"）。

第 1 步之前先过听错表：整句对上表里的写法就换成它对应的说法，再照上面的顺序判。
规范化以后先查口令表：整句对上就直接选中那个能力或者停下，不问判断服务，之后和别的指令走同一条路。

否定和犹豫在接了判断服务之后不拦（例如"先别往前走"），没接时规则拦下交慢脑。

输出的结论：可以做（带能力和参数）、停下、交慢脑（带原因）。区别记在 reason 里，用于统计和微调。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from robot_brain.catalog import check_args
from robot_brain.component import Component
from robot_brain.fast import grammar, numbers, rules

if TYPE_CHECKING:
    from robot_brain.catalog import Capability, Catalog
    from robot_brain.fast.judge import JudgeLink

log = logging.getLogger(__name__)

ACT, SLOW, STOP, ASK = "act", "slow", "stop", "ask"
STOP_LABEL = "stop"    # labels 里的保留键：叫停这一项的措辞
NONE_LABEL = "none"    # labels 里的保留键：以上都不是（闲聊、提问、白名单外的事）这一项的措辞

_FILLER = re.compile(r"[\s，。,.!！?？~～、；;：:]")


def bare(text: str) -> str:
    """去掉标点和空白：听错表按整句对，识别结果带不带句号都算同一句。"""
    return _FILLER.sub("", text)


def misheard_problem(heard: str, meant: str) -> str:
    """听错表的一行写得对不对；不对回原因，对回空串。

    左边（听成的写法）不能是语法本来认得的说法：那是把一句好好的指令改成别的。右边（其实是哪句）必须是语法
    认得的说法：认不出的话换了也没用，多半是写错了字。
    """
    if not isinstance(heard, str) or not isinstance(meant, str) or not bare(heard) or not bare(meant):
        return "两边都要是非空的字"
    key = numbers.normalize(bare(heard))
    if grammar.parse(key) is not None or grammar.is_stop(key):
        return f"「{heard}」本来就是一句认得的指令，不能改成别的"
    goal = numbers.normalize(meant)
    if grammar.parse(goal) is None and not grammar.is_stop(goal):
        return f"「{meant}」不是快脑认得的说法"
    return ""


def beyond_problem(word: str) -> str:
    """`[core.fast] beyond` 的一个词写得对不对；不对回原因，对回空串。

    这个词本身不能是语法认得的指令或者叫停：写进来以后带它的句子都交慢脑，那句指令快脑就再也不做了。"""
    if not isinstance(word, str) or not bare(word):
        return "要是非空的字"
    key = numbers.normalize(bare(word))
    if grammar.parse(key) is not None or grammar.is_stop(key):
        return f"「{word}」本来就是一句快脑认得的指令，写进来它就再也不由快脑做了"
    return ""


def phrase_problem(phrase: str, target: str, *, exact: bool = False) -> str:
    """`[core.fast.phrases]` 的一行写得对不对；不对回原因，对回空串。

    默认保留语法已有的说法。整句模式也禁止把叫停映射为动作。"""
    if not isinstance(phrase, str) or not bare(phrase):
        return "要是非空的字"
    if not isinstance(target, str) or (target != STOP_LABEL and not target.partition(":")[2].strip()):
        return f"右边要是能力 id（body:...）或者 {STOP_LABEL}"
    key = numbers.normalize(bare(phrase))
    if (not exact and (grammar.parse(key) is not None or grammar.is_dismiss(key))) or (
            target != STOP_LABEL and grammar.is_stop(key)):
        return f"「{phrase}」本来就是一句认得的指令，不能改成别的"
    return ""


@dataclass(frozen=True)
class Match:
    """一个可以执行的步骤：能力、补好默认值的参数、为什么认成它。"""

    cap: Capability
    args: dict[str, Any]
    why: str


@dataclass(frozen=True)
class Decision:
    kind: str                 # act / slow / stop；ask 表示还要问判断服务
    text: str                 # 规范化以后的句子
    reason: str               # 交慢脑的原因；act 时是空串
    matches: tuple[Match, ...] = ()
    confidence: float = 0.0
    latency_ms: float = 0.0
    hint: grammar.Want | None = None   # 语法抽出来的数值，判断服务选中能力后填参数用

    @property
    def steps(self) -> tuple[Match, ...]:
        return self.matches


class FastBrain(Component):
    """规则和语法必有；判断服务可选，接上就由它选动作。只出结论，不执行。"""

    name = "fast"

    def __init__(self, catalog: Catalog, judge: JudgeLink | None = None,
                 labels: dict[str, str] | None = None, misheard: dict[str, str] | None = None,
                 beyond: list[str] | None = None, phrases: dict[str, str] | None = None,
                 exact: bool = False, replies: dict[str, str] | None = None,
                 confirm_phrases: dict[str, str] | None = None) -> None:
        self.catalog = catalog
        self.judge = judge
        # 选项的措辞由 deploy 按能力配；没配的用能力标题。
        # 两个保留键：STOP_LABEL / NONE_LABEL。
        self.labels = dict(labels or {})
        # 听错表：识别稳定地把某句指令听成的写法 → 它其实是哪句。按去掉标点的整句对
        self.misheard = {bare(heard): meant for heard, meant in (misheard or {}).items()}
        # 这台机器人标准词表以外的动作词：句子里有就交慢脑。长的在前，原因里记的是最具体的那个
        self.beyond = tuple(sorted({bare(w) for w in beyond or ()}, key=lambda w: (-len(w), w)))
        # 口令表：整句 → 能力 id 或 STOP_LABEL。标准词表没有的能力（跟随、巡检）靠它离线用
        self.exact = exact
        self.replies = {numbers.normalize(bare(k)): v for k, v in (replies or {}).items()}
        self.confirm_phrases = {numbers.normalize(bare(k)): v for k, v in (confirm_phrases or {}).items()}
        self.phrases = {numbers.normalize(bare(said)): target for said, target in (phrases or {}).items()}

    def _heard(self, text: str) -> str:
        """整句（去掉标点和空白）对上听错表就换成它对应的说法；句子里只是夹着这几个字不换。"""
        meant = self.misheard.get(bare(text))
        if meant is None:
            return text
        log.info("应用听错表修正")
        return meant

    def dismisses(self, text: str) -> bool:
        """这句话是不是让机器人别说了、回到等唤醒（"退下""闭嘴"，`grammar.is_dismiss`）。听错表照常先过一遍。"""
        norm = numbers.normalize(self._heard(text))
        if self.exact and bare(norm) in self.phrases:
            return False
        return grammar.is_dismiss(norm)

    def decide(self, text: str) -> Decision:
        started = time.monotonic()
        norm = numbers.normalize(self._heard(text))
        decision = self._decide(norm)
        return Decision(**{**decision.__dict__, "latency_ms": round((time.monotonic() - started) * 1000, 3)})

    def _decide(self, norm: str, ask: bool | None = None) -> Decision:
        """ask=None 按判断服务现在在不在；ask=False 是不接判断服务时的路子（没答案时退回它）。"""
        if ask is None:
            ask = self.judge is not None and self.judge.ready
        target = self.phrases.get(bare(norm))
        if target == STOP_LABEL or grammar.direct_stop(norm):
            return Decision(STOP, norm, "stop：明确的停止口令")
        if target is not None:
            return self._named(norm, target)
        if bare(norm) in self.replies:
            return Decision("reply", norm, self.replies[bare(norm)])
        if bare(norm) in self.confirm_phrases:
            return self._named(norm, self.confirm_phrases[bare(norm)], confirm=True)
        stop_words = grammar.is_stop(norm)
        stop = not ask and stop_words
        hit = rules.intercept(norm, judge=ask, stop=stop_words, beyond=self.beyond)
        if hit is not None:
            return Decision(SLOW, norm, f"{hit[0]}：{hit[1]}")
        if ask:
            # 判断服务选动词，语法抽数值：把语法结果带着，选中能力后填参数
            hint = None if self.exact else grammar.parse(norm)
            if hint is not None and (why := self._outside(hint)):
                # 语法已经认出是白名单外的事（例如去某个地方）：不问判断服务。它只能在白名单里挑，
                # 问了就会硬挑一个，把该给慢脑的话接走
                return Decision(SLOW, norm, why)
            return Decision(ASK, norm, "", hint=hint)
        if self.exact:
            return Decision(SLOW, norm, "phrase：没有匹配的整句口令")
        if stop:
            return Decision(STOP, norm, "stop：语法认出是叫停")
        want = grammar.parse(norm)
        if want is None:
            return Decision(SLOW, norm, "grammar：语法认不出明确的动作")
        return self._resolve(norm, want)

    def _named(self, norm: str, cap_id: str, *, confirm: bool = False) -> Decision:
        """普通口令仅匹配 normal，确认口令仅匹配 elevated。可用性与限权由仲裁器复核。"""
        cap = self.catalog.items.get(cap_id)
        if cap is None:
            return Decision(SLOW, norm, f"catalog：目录里没有口令点名的 {cap_id}")
        if cap.risk != ("elevated" if confirm else "normal"):
            return Decision(SLOW, norm, f"risk：{cap.title}是 {cap.risk}，快脑不直接执行")
        filled, err = check_args(cap.input_schema, {})
        if err:
            return Decision(SLOW, norm, f"args：{cap.title} 的参数对不上（{err}）")
        return Decision("confirm" if confirm else ACT, norm, "", (Match(cap, filled, "phrase：口令点名"),), 1.0)

    async def consult(self, decision: Decision, text: str) -> Decision:
        """把一句话交给判断服务定动词（`decide` 返回 ask 时调用）。

        - 答"停下"：STOP。
        - 答某个能力：用它，参数从句子的数值来，缺的用能力描述符的默认值；参数不对（例如超过范围）交慢脑。
        - 答"以上都不是"：交慢脑（闲聊、提问、要做白名单外的事都走这条）。
        - 没有答案、选中那个自己没过门限：退回语法。判断服务是可选加速，不能变成门禁。
        """
        if decision.kind != ASK or self.judge is None:
            return decision
        options = self._options()
        if not options:
            return self.fallback(decision)
        started = time.monotonic()
        verdict = await self.judge.choose(decision.text, self._criteria(options))
        ms = (time.monotonic() - started) * 1000
        if verdict is None:
            log.info("判断服务没给答案（%.0f ms），退回语法", ms)
            return self.fallback(decision)
        log.info("判断服务选了「%s」（%.2f，%.0f ms）", verdict.choice, verdict.picked, ms)
        config = self.judge.config
        stop_label = self.labels.get(STOP_LABEL, "停下")
        none_label = self.labels.get(NONE_LABEL, "以上都不是")
        if verdict.choice == stop_label:
            return Decision(STOP, decision.text, "judge：用户让停下", confidence=verdict.picked)
        if verdict.choice == none_label:
            return Decision(SLOW, decision.text, f"judge：以上都不是（{verdict.picked:.2f}）")
        if verdict.picked < config.intent_threshold:
            return self.fallback(decision, f"judge：选中「{verdict.choice}」只有 {verdict.picked:.2f}，退回语法")
        cap = options.get(verdict.choice)
        if cap is None:
            return self.fallback(decision, f"judge：答案「{verdict.choice}」不在选项里")
        return self._from_judge(decision, cap, verdict.picked)

    # ---- 判断服务的选项 ----

    def _in_scope(self, cap: Capability) -> bool:
        """S1 只决定点名的那些动作（`deploy` 的措辞表就是白名单），其余一律交慢脑。

        没配措辞表时不收窄，按能力目录里所有 `normal` 风险的能力（测试和离线用）。
        导航、多步、查询这类不是"运控指令"的，靠不写进白名单排除，不靠代码里写死。
        """
        return not self.labels or cap.id in self.labels

    def _outside(self, want: grammar.Want) -> str:
        """语法认出的说法有没有白名单里、现在能用的能力接；没有就返回交慢脑的原因，有就返回空串。

        两步的（往左走两米）每一步都要有；机器人没有主选时（没有转向），alternatives（横移）有就算。
        """
        why = ""
        for one in self._ways(want):
            if one.standard_id == "_two_step":
                why = next((w for step in one.args["steps"] if (w := self._outside(step))), "")
                if not why:
                    return ""
                continue
            if any(c.standard_id == one.standard_id and c.available and self._in_scope(c)
                   for c in self.catalog.items.values()):
                return ""
        return why or f"scope：语法认出是「{want.why}」，快脑能做的能力里没有它（白名单外，或者目录里没有）"

    def _has(self, want: grammar.Want) -> bool:
        """机器人有没有这种说法要的能力，不看白名单、也不看此刻能不能用。"""
        if want.standard_id == "_two_step":
            return all(self._has(step) for step in want.args["steps"])
        return any(c.standard_id == want.standard_id for c in self.catalog.items.values())

    def _ways(self, want: grammar.Want) -> tuple[grammar.Want, ...]:
        """主选，加上机器人没有主选时才退的 alternatives（例如本体只支持横移时的替代动作）。
        机器人有、只是白名单不收或此刻不能用的，不退：交慢脑照主选做，不换一种做法。"""
        return (want,) if self._has(want) else (want, *want.alternatives)

    def _options(self) -> dict[str, Capability]:
        """给判断服务的选项：白名单里、能用的、`normal` 风险、措辞不重样的。"""
        if self.judge is None:
            return {}
        limit = max(3, self.judge.max_options) - 2  # 留两个给"停下"和"以上都不是"
        out: dict[str, Capability] = {}
        for cap in self.catalog.items.values():
            if len(out) >= limit:
                log.warning("快脑可执行的能力超过判断服务的选项上限，后面的只走慢脑")
                break
            if not cap.available or cap.risk != "normal" or not self._in_scope(cap):
                continue
            label = self.labels.get(cap.id, cap.title)
            if label in out:
                log.warning("两个能力配了同一个选项措辞「%s」，只用先出现的", label)
                continue
            out[label] = cap
        return out

    def _criteria(self, options: dict[str, Capability]) -> dict[str, str]:
        criteria = {label: (cap.description or cap.title) for label, cap in options.items()}
        criteria[self.labels.get(STOP_LABEL, "停下")] = "停下，别再动（用户要机器人马上停住）"
        # 不只是闲聊：要做上面没列出的事（去某个地方、比心）也是这一项，否则判断服务会在白名单里硬挑一个
        criteria[self.labels.get(NONE_LABEL, "以上都不是")] = "闲聊、提问，或者要机器人做上面没有列出的事"
        return criteria

    def _from_judge(self, decision: Decision, cap: Capability, confidence: float) -> Decision:
        # 若判断服务给出的能力不接受用户说出的方向或数值，交给慢脑处理。
        direction, quantity = grammar.spatial(decision.text)
        props = (cap.input_schema or {}).get("properties") or {}
        numeric = any(isinstance(p, dict) and p.get("type") in ("number", "integer") for p in props.values())
        extra = [what for what, said, takes in (("方向", direction, "direction" in props), ("数值", quantity, numeric))
                 if said and not takes]
        if extra:
            return Decision(
                SLOW, decision.text, f"args：句子里有{'和'.join(extra)}，{cap.title} 不收（可能是听错的句子）"
            )
        hint = decision.hint
        if hint is not None and hint.standard_id == "_two_step":
            # 往左走两米：判断服务选中了两步里的任何一步，就按语法拆的两步做（它选的是动作本身）
            if any(one.standard_id == cap.standard_id for one in hint.args["steps"]):
                steps = self._two_step(decision.text, hint, confidence)
                if steps.kind == ACT:
                    return steps
        # 数值从语法认出的那种说法来；主选对不上就看 alternatives（往左走两米、没有转向：横移的方向和距离）
        args = next((one.args for one in ((hint, *hint.alternatives) if hint is not None else ())
                     if one.standard_id == cap.standard_id), {})
        filled, err = check_args(cap.input_schema, args)
        if err:
            return Decision(SLOW, decision.text, f"args：{cap.title} 的参数对不上（{err}）")
        if cap.risk != "normal":
            return Decision(SLOW, decision.text, f"risk：{cap.title}是 {cap.risk}，快脑不直接执行")
        return Decision(ACT, decision.text, "", (Match(cap, filled, "judge：判断服务选中"),), confidence)

    def fallback(self, decision: Decision, why: str = "") -> Decision:
        """没有答案（或者答案不可信）：照不接判断服务时的路子重新判一遍，不能只拿语法抽出的动作去做。

        接了判断服务时否定、犹豫不在规则这层拦，叫停也交给它选；没了它，这些都要回到规则和关键词：
        "不要往前走"交慢脑，"停下"确定性停下。
        """
        done = self._decide(decision.text, ask=False)
        if done.kind in (ACT, STOP) or not why:
            return done
        return Decision(SLOW, done.text, f"{why}；{done.reason}")

    # ---- 语法（没接判断服务，或者没有答案时） ----

    def _resolve(self, norm: str, want: grammar.Want) -> Decision:
        """把语法认出的标准能力换成能力目录里的那一项；机器人没有就按 alternatives 退，再没有交慢脑。"""
        reason = f"catalog：目录里没有能接这个说法的能力（{want.why}）"
        for one in self._ways(want):
            if one.standard_id == "_two_step":
                done = self._two_step(norm, one)
                if done.kind == ACT:
                    return done
                reason = done.reason
                continue  # 两步里有一步做不了：试下一种（没有转向就横移）
            match, why = self._one(one)
            if match is None:
                reason = why if why.split("：")[0] in ("risk", "scope") else reason
                continue  # 这个说法目录里不支持：试下一种
            return self._verdict(norm, [match], one)
        return Decision(SLOW, norm, reason)

    def _two_step(self, norm: str, want: grammar.Want, confidence: float = 1.0) -> Decision:
        steps: list[Match] = []
        for one in want.args["steps"]:
            match, why = self._one(one)
            if match is None:
                return Decision(SLOW, norm, f"catalog：{why}")
            if confidence < 1.0:
                match = Match(match.cap, match.args, "judge：判断服务选中")
            steps.append(match)
        return self._verdict(norm, steps, want, confidence)

    def _one(self, want: grammar.Want) -> tuple[Match | None, str]:
        """按 standard_id 和能力参数找目录项。找不到返回 (None, 原因)。

        白名单外的能力（配了措辞表时）不认：语法认出了也不执行，交慢脑。
        """
        for cap in self.catalog.items.values():
            if cap.standard_id != want.standard_id or not cap.available:
                continue
            if not self._in_scope(cap):
                return None, f"scope：{cap.title}不在快脑的白名单里"
            filled, err = check_args(cap.input_schema, want.args)
            if err:
                continue  # 这个能力接不了这个参数（例如方向不支持）：看下一个
            if cap.risk != "normal":
                return None, f"risk：{cap.title}是 {cap.risk}，快脑不直接执行"
            return Match(cap, filled, want.why), ""
        return None, f"目录里没有支持这个说法的 {want.standard_id}"

    @staticmethod
    def _verdict(norm: str, steps: list[Match], want: grammar.Want, confidence: float = 1.0) -> Decision:
        return Decision(ACT, norm, "", tuple(steps), confidence, 0.0, want)
