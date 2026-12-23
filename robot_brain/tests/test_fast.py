"""快脑：规范化、规则、语法，单独测（不起进程）。另有一组端到端用例看它和仲裁器、执行器怎么衔接。

这里是没接判断服务的基线：规则 + 语法 + 叫停。接上判断服务之后由它选动作的那组在 test_intent_plugin.py。
"""

import unittest

from robot_brain.catalog import from_body
from robot_brain.fast import ACT, SLOW, STOP, FastBrain, beyond_problem, misheard_problem, phrase_problem
from robot_brain.fast import grammar, numbers, rules
from robot_brain.fast.judge import JudgeConfig, Verdict

def standard_caps():
    """按本体契约的标准能力词表造一份描述符：范围、默认值照 fake runtime，补上它没有的几项。"""

    def cap(local, standard, title, props=None, required=None, effects=(), risk="normal", kind="motion"):
        return {"capability_id": local, "standard_id": standard, "version": "1", "kind": kind, "title": title,
                "description": title, "risk_class": risk,
                "input_schema": {"type": "object", "properties": props or {}, "required": required or []},
                "expected_effects": list(effects), "resumable": True, "max_duration_s": 30, "available": True}

    return [
        cap("move_relative", "motion.move_relative", "走一段距离",
            {"direction": {"enum": ["forward", "backward", "left", "right"]},
             "distance_m": {"type": "number", "minimum": 0.1, "maximum": 3.0, "default": 1.0}},
            ["direction"], ["relative_distance_reached"]),
        cap("rotate_relative", "motion.rotate_relative", "原地转身",
            {"direction": {"enum": ["clockwise", "counterclockwise"]},
             "angle_deg": {"type": "number", "minimum": 1, "maximum": 360, "default": 90}},
            ["direction"], ["relative_heading_reached"]),
        cap("navigate_place", "motion.navigate_place", "去一个地方",
            {"place": {"enum": ["客厅", "厨房"]}}, ["place"], ["place_reached"]),
        cap("stand", "posture.stand", "站起来"),
        cap("sit", "posture.sit", "坐下"),
        cap("lie_down", "posture.lie_down", "趴下"),
        cap("wave", "gesture.wave", "打招呼"),
        cap("look_around", "perception.look_around", "环顾四周", effects=["surroundings_captured"]),
    ]


# 测试本体配置提供的非标准动作词表。
GO2_BEYOND = ["跳", "舞", "空翻", "跟头", "筋斗", "翻滚", "打滚", "倒立", "直立", "比心", "比个心", "握手", "作揖"]


def make_brain(capabilities=None, **kw):
    """只用到 items；Catalog 的其他部分（本体连接）这里不碰。"""

    class Items:
        items = {
            c.id: c for c in (from_body(d) for d in (capabilities if capabilities is not None else standard_caps()))
        }

    return FastBrain(Items(), **kw)


class NumbersTest(unittest.TestCase):
    def test_chinese_numerals_with_units(self):
        cases = {
            "左转三十度": "左转30度",
            "退后两米": "退后2米",
            "往前走一米": "往前走1米",
            "往左挪一点五米": "往左挪1.5米",
            "向前走半米": "向前走0.5米",
            "往前两厘米": "往前2厘米",
            "右转九十度": "右转90度",
            "走两步": "走2步",
            "转一百八十度": "转180度",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(numbers.normalize(text), want)

    def test_non_numeric_uses_are_left_alone(self):
        for text in ("往前走一点", "等一下", "一会儿再说", "一起走", "一直往前"):
            with self.subTest(text=text):
                self.assertEqual(numbers.normalize(text), text)

    def test_fullwidth_digits(self):
        self.assertEqual(numbers.normalize("往前走１.５米"), "往前走1.5米")


class RulesTest(unittest.TestCase):
    def test_negation_hesitation_multi_condition_time_question(self):
        cases = {
            "别往前走": "negate",
            "先不要动": "negate",
            "等一下再跳舞": "hesitate",
            "先往前走再左转": "multi",
            "坐下然后挥手": "multi",
            "如果有人来了你就招手": "condition",
            "一会儿我叫你的时候你再过来": "time",
            "你会跳舞吗": "question",
            "现在几点了": "question",
            "你可以坐下吗？我只是问问": "question",
            "等我说开始你再往前走": "condition",
            "我刚才坐下了": "narrate",
            "他说要往后退": "narrate",
            "小狗趴下的样子好可爱": "narrate",
            "视频里那只狗在挥手": "narrate",
            "前面路口右转就到了": "narrate",
        }
        for text, rule in cases.items():
            with self.subTest(text=text):
                hit = rules.intercept(numbers.normalize(text))
                self.assertIsNotNone(hit, text)
                self.assertEqual(hit[0], rule)

    def test_polite_requests_are_not_questions(self):
        for text in ("麻烦你往前走一点好吗", "能不能帮我转个身", "请坐下", "你可以给我比个心吗"):
            with self.subTest(text=text):
                hit = rules.intercept(numbers.normalize(text))
                # 请求说法不算问句；"比个心"是词表外的动作，另有一条规则交慢脑（不是因为它像问句）
                self.assertIn(hit and hit[0], (None, "beyond"))

    def test_plain_commands_pass(self):
        # 提到"我 / 他"但在跟机器人说的（有"你"、不在句首）不算转述
        for text in ("往前走", "左转三十度", "停下", "打个招呼", "和他打个招呼", "我要你坐下", "在原地转一圈"):
            with self.subTest(text=text):
                self.assertIsNone(rules.intercept(numbers.normalize(text)))


class GrammarTest(unittest.TestCase):
    def parse(self, text):
        return grammar.parse(numbers.normalize(text))

    def test_standard_capabilities(self):
        cases = {
            "往前走一米": ("motion.move_relative", {"direction": "forward", "distance_m": 1.0}),
            "退后两米": ("motion.move_relative", {"direction": "backward", "distance_m": 2.0}),
            "左转三十度": ("motion.rotate_relative", {"direction": "counterclockwise", "angle_deg": 30.0}),
            "往右转一点": ("motion.rotate_relative", {"direction": "clockwise"}),
            "转身": ("motion.rotate_relative", {"direction": "clockwise", "angle_deg": 180.0}),
            "转一圈": ("motion.rotate_relative", {"direction": "clockwise", "angle_deg": 360.0}),
            "向左转一圈": ("motion.rotate_relative", {"direction": "counterclockwise", "angle_deg": 360.0}),
            "转一圈看看": ("perception.look_around", {}),
            "向左平移": ("motion.move_relative", {"direction": "left"}),
            "往右边靠一靠": ("motion.move_relative", {"direction": "right"}),
            "站起来": ("posture.stand", {}),
            "坐好": ("posture.sit", {}),
            "趴下": ("posture.lie_down", {}),
            "挥挥手": ("gesture.wave", {}),
        }
        for text, (standard, args) in cases.items():
            with self.subTest(text=text):
                want = self.parse(text)
                self.assertIsNotNone(want)
                self.assertEqual(want.standard_id, standard)
                self.assertEqual(want.args, args)

    def test_walk_side_with_distance_splits_into_two_steps(self):
        want = self.parse("往左走两米")
        self.assertEqual(want.standard_id, "_two_step")
        turn, walk = want.args["steps"]
        self.assertEqual((turn.standard_id, turn.args["angle_deg"]), ("motion.rotate_relative", 90.0))
        self.assertEqual(walk.args, {"direction": "forward", "distance_m": 2.0})

    def test_walk_side_without_distance_goes_slow(self):
        self.assertIsNone(self.parse("往左走"))

    def test_place_needs_a_place(self):
        self.assertEqual(self.parse("去厨房").args, {"place": "厨房"})
        self.assertIsNone(self.parse("到我这边来"))

    def test_unknown_actions_are_not_guessed(self):
        for text in ("比个心", "跳个舞", "过来", "蹲下", "转九十度"):
            with self.subTest(text=text):
                self.assertIsNone(self.parse(text))


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.brain = make_brain()

    def test_act_with_defaults(self):
        d = self.brain.decide("往前走")
        self.assertEqual(d.kind, ACT)
        self.assertEqual([(m.cap.id, m.args) for m in d.matches],
                         [("body:move_relative", {"direction": "forward", "distance_m": 1.0})])
        self.assertGreaterEqual(d.latency_ms, 0)

    def test_two_steps(self):
        d = self.brain.decide("往左走两米")
        self.assertEqual(d.kind, ACT)
        self.assertEqual([(m.cap.standard_id, m.args) for m in d.matches],
                         [("motion.rotate_relative", {"direction": "counterclockwise", "angle_deg": 90.0}),
                          ("motion.move_relative", {"direction": "forward", "distance_m": 2.0})])

    def test_missing_capability_goes_slow(self):
        caps = [c for c in standard_caps() if c.get("standard_id") != "posture.stand"]
        d = make_brain(caps).decide("站起来")
        self.assertEqual(d.kind, SLOW)
        self.assertIn("catalog", d.reason)

    def test_unsupported_direction_goes_slow(self):
        caps = standard_caps()
        move = next(c for c in caps if c["capability_id"] == "move_relative")
        move["input_schema"]["properties"]["direction"]["enum"] = ["forward", "backward"]
        caps = [c for c in caps if c["capability_id"] != "rotate_relative"]
        d = make_brain(caps).decide("向左平移")
        self.assertEqual(d.kind, SLOW)  # 没有横移，也没有转向能力包住：交慢脑
        self.assertIn("catalog", d.reason)

    def test_shift_without_lateral_goes_slow_not_turning(self):
        # 有转向、没有横移：原来改成原地转 90°，那不是用户说的"平移"；只有缺少转向能力时才允许用横移替代转向
        for drop in ("move_relative", "lateral"):
            with self.subTest(drop=drop):
                caps = standard_caps()
                if drop == "lateral":
                    move = next(c for c in caps if c["capability_id"] == "move_relative")
                    move["input_schema"]["properties"]["direction"]["enum"] = ["forward", "backward"]
                else:
                    caps = [c for c in caps if c["capability_id"] != "move_relative"]
                self.assertEqual(make_brain(caps).decide("向右平移半米").kind, SLOW)

    def test_side_walk_without_turning_uses_the_sidestep(self):
        # 没有转向的机器人，"往左走两米"改用横移（声明了的话），两样都没有交慢脑
        caps = [c for c in standard_caps() if c["capability_id"] != "rotate_relative"]
        d = make_brain(caps).decide("往左走两米")
        self.assertEqual(d.kind, ACT, d.reason)
        self.assertEqual([(m.cap.standard_id, m.args) for m in d.matches],
                         [("motion.move_relative", {"direction": "left", "distance_m": 2.0})])
        move = next(c for c in caps if c["capability_id"] == "move_relative")
        move["input_schema"]["properties"]["direction"]["enum"] = ["forward", "backward"]
        self.assertEqual(make_brain(caps).decide("往左走两米").kind, SLOW)

    def test_elevated_is_not_executed(self):
        caps = standard_caps()
        self.assertEqual(make_brain(caps).decide("挥挥手").kind, ACT)
        elevated_wave = [dict(c, risk_class="elevated") if c["capability_id"] == "wave" else c for c in caps]
        d = make_brain(elevated_wave).decide("挥挥手")
        self.assertEqual(d.kind, SLOW)  # 快脑只直接执行 normal 风险
        self.assertIn("elevated", d.reason)

    def test_rule_and_grammar_reasons_are_recorded(self):
        self.assertTrue(self.brain.decide("别往前走").reason.startswith("negate"))
        self.assertTrue(self.brain.decide("唱首歌").reason.startswith("grammar"))
        self.assertTrue(make_brain(beyond=GO2_BEYOND).decide("跳个舞").reason.startswith("beyond"))

    def test_distance_out_of_range_goes_slow(self):
        d = self.brain.decide("往前走十米")
        self.assertEqual(d.kind, SLOW)  # 超过描述符的 3.0 米上限：check_args 不通过，不猜


class BeyondVocabularyTest(unittest.IsolatedAsyncioTestCase):
    """跳、空翻、倒立这类标准词表以外的动作交慢脑：语法不认这些词，却认同一句里的方向。"""

    SENTENCES = ("向前跳一下", "往前跳", "跳起来", "来个后空翻", "向后翻个跟头", "转个跟头", "倒立", "直立起来",
                 "比个心", "往前翻滚", "跟我握手", "跳个舞", "来段舞蹈", "原地转着舞一个")

    def test_grammar_alone_would_have_walked_or_turned(self):
        for text, standard_id in (("向前跳一下", "motion.move_relative"), ("往前翻滚", "motion.move_relative"),
                                  ("转个跟头", None)):
            with self.subTest(text=text):
                want = grammar.parse(numbers.normalize(text))
                self.assertEqual(want.standard_id if want else None, standard_id)

    def test_they_go_to_the_slow_brain(self):
        brain = make_brain(beyond=GO2_BEYOND)
        for text in self.SENTENCES:
            with self.subTest(text=text):
                d = brain.decide(text)
                self.assertEqual((d.kind, d.reason.split("：")[0]), (SLOW, "beyond"))
        self.assertIn("「比个心」", brain.decide("给我比个心").reason, "原因里记的是最具体的那个词")

    def test_the_words_come_from_deploy_not_from_the_brain(self):
        """各家的非标准动作不一样：词表在 [core.fast] beyond，不写在 robot_brain 里。"""
        self.assertEqual(make_brain().decide("向前跳一下").kind, ACT, "没配词表：没有这条规则，语法照它认得的做")
        bow = make_brain(beyond=["鞠躬"])           # 另一台机器人的非标准动作
        self.assertEqual(bow.decide("向前鞠躬").reason.split("：")[0], "beyond")
        self.assertEqual(bow.decide("向前跳一下").kind, ACT)
        self.assertEqual(bow.decide("别鞠躬了，停下").kind, STOP, "叫停不拦")

    def test_the_site_vocabulary_is_not_shared_between_robots(self):
        first = make_brain(beyond=GO2_BEYOND)
        second = make_brain(beyond=["鞠躬"])
        self.assertEqual(first.decide("向前跳一下").kind, SLOW)
        self.assertEqual(second.decide("向前跳一下").kind, ACT)

    def test_a_word_the_grammar_already_obeys_is_refused(self):
        self.assertEqual(beyond_problem("空翻"), "")
        self.assertIn("本来就是", beyond_problem("坐下"))
        self.assertIn("本来就是", beyond_problem("停下"))
        self.assertIn("非空", beyond_problem(" "))

    async def test_the_judge_is_not_asked(self):
        asked = []

        class Judge:
            ready, config, max_options = True, JudgeConfig(), 64

            async def choose(self, text, criteria):
                asked.append(text)
                return Verdict("往前走", 0.99)

        brain = make_brain(judge=Judge(), beyond=GO2_BEYOND)
        for text in self.SENTENCES:
            with self.subTest(text=text):
                self.assertEqual(brain.decide(text).kind, SLOW)
        self.assertEqual(asked, [])

    def test_a_stop_is_still_a_stop(self):
        self.assertEqual(make_brain(beyond=GO2_BEYOND).decide("别跳了，停下").kind, STOP)
        self.assertEqual(make_brain(beyond=GO2_BEYOND).decide("停止翻跟头").kind, STOP)


class DismissTest(unittest.TestCase):
    """"退下 / 闭嘴"这类让机器人别说了、回到等唤醒的话：只认整句。"""

    YES = (
        "退下",
        "退下吧",
        "你退下",
        "你可以退下了",
        "闭嘴",
        "闭嘴。",
        "你闭嘴吧",
        "住口",
        "安静",
        "安静点",
        "安静一下",
        "别说了",
        "别说话了",
        "不要说了",
        "别吵了",
        "不聊了",
        "没事了",
        "不用了",
        "好了，没事了",
        "行了别说了",
        "待命",
    )
    NO = ("后退", "往后退一米", "退一步", "他让我闭嘴", "找个安静的地方", "别说了往前走", "不用了你先坐下", "没事了吗",
          "别动", "停下", "趴下", "坐下", "不用转身", "安静地坐下", "你好", "没事的话往前走")

    def test_whole_sentences_only(self):
        for text in self.YES:
            with self.subTest(text=text):
                self.assertTrue(grammar.is_dismiss(text))
        for text in self.NO:
            with self.subTest(text=text):
                self.assertFalse(grammar.is_dismiss(text))

    def test_none_of_them_is_a_stop_or_a_command(self):
        """叫停（会取消动作）和退下（不动动作）不能撞车；这些话也不能被语法当成动作。"""
        for text in self.YES:
            with self.subTest(text=text):
                self.assertFalse(grammar.is_stop(numbers.normalize(text)))
                self.assertIsNone(grammar.parse(numbers.normalize(text)))

    def test_the_misheard_table_applies(self):
        brain = make_brain(misheard={"腿下": "退下"})
        self.assertTrue(brain.dismisses("腿下。"))
        self.assertFalse(brain.dismisses("往前走"))


class MisheardTest(unittest.IsolatedAsyncioTestCase):
    """听错表：识别稳定地把一句指令听成别的字，整句对上就按它其实是哪句处理。"""

    TABLE = {"好下": "趴下", "爬下": "趴下"}

    def test_whole_sentence_is_taken_as_what_it_means(self):
        brain = make_brain(misheard=self.TABLE)
        for text in ("好下。", "好下", " 爬下！", "好，下。"):
            with self.subTest(text=text):
                d = brain.decide(text)
                self.assertEqual((d.kind, [m.cap.id for m in d.matches], d.text), (ACT, ["body:lie_down"], "趴下"))

    def test_only_the_whole_sentence_counts(self):
        brain = make_brain(misheard=self.TABLE)
        for text in ("这个好下饭", "好下去", "从楼梯上爬下来", "你好下午好"):
            with self.subTest(text=text):
                self.assertEqual(brain.decide(text).kind, SLOW)
        self.assertEqual(make_brain().decide("好下。").kind, SLOW)  # 没配表：照原样

    async def test_the_judge_is_asked_about_what_it_means(self):
        asked = []

        class Judge:
            ready, config, max_options = True, JudgeConfig(), 64

            async def choose(self, text, criteria):
                asked.append(text)
                return Verdict("趴下", 0.99)

        brain = make_brain(judge=Judge(), misheard=self.TABLE)
        d = brain.decide("好下。")
        self.assertEqual(d.kind, "ask")
        d = await brain.consult(d, "好下。")
        self.assertEqual((asked, d.kind, [m.cap.id for m in d.matches]), (["趴下"], ACT, ["body:lie_down"]))

    def test_table_rows_are_checked(self):
        self.assertEqual(misheard_problem("好下", "趴下"), "")
        self.assertEqual(misheard_problem("好下。", "别动"), "")
        self.assertIn("本来就是", misheard_problem("坐下", "趴下"))        # 把一句好好的指令改成别的
        self.assertIn("本来就是", misheard_problem("停下", "趴下"))
        self.assertIn("不是快脑认得", misheard_problem("好下", "比个心"))  # 换了也没用，多半写错了字
        self.assertIn("非空", misheard_problem("。", "趴下"))
        self.assertIn("非空", misheard_problem("好下", 3))


class PhraseTest(unittest.TestCase):
    """口令表：整句点名标准词表以外的能力，或者当作叫停。"""

    TABLE = {"跟着我": "body:follow", "跟我走两步": "body:follow", "跳一下": "body:jump", "去厨房": "body:gone",
             "走一段": "body:move_relative", "别跟了": "stop"}

    @staticmethod
    def brain(**kw):
        extra = {"version": "1", "kind": "motion", "description": "", "expected_effects": [], "resumable": False,
                 "input_schema": {"type": "object", "properties": {}}, "max_duration_s": 60, "available": True}
        caps = standard_caps() + [dict(extra, capability_id="follow", title="跟随", risk_class="normal"),
                                  dict(extra, capability_id="jump", title="跳", risk_class="elevated")]
        return make_brain(caps, phrases=PhraseTest.TABLE, **kw)

    def test_exact_routes_do_not_reinterpret_unmatched_commands(self):
        brain = self.brain(exact=True, confirm_phrases={"表演一次": "body:jump"}, replies={"表演": "哪一个？"})
        self.assertEqual(brain.decide("表演").kind, "reply")
        self.assertEqual(brain.decide("表演一次").kind, "confirm")
        self.assertEqual(brain.decide("跳一下").kind, SLOW)
        self.assertEqual(brain.decide("往前走一米").kind, SLOW)
        self.assertEqual(brain.decide("停下").kind, STOP)
        self.assertTrue(phrase_problem("停下", "body:follow", exact=True))
        self.assertFalse(phrase_problem("胸前挥手", "body:follow", exact=True))

    def test_whole_sentence_picks_the_capability_or_stops(self):
        class Judge:
            ready, config, max_options = True, JudgeConfig(), 64

        for judge in (None, Judge()):        # 口令不问判断服务
            brain = self.brain(judge=judge)
            for text in ("跟着我", "跟着我。", " 跟着，我！", "跟我走二步", "跟我走2步"):
                with self.subTest(text=text, judge=judge is not None):
                    d = brain.decide(text)
                    self.assertEqual((d.kind, [m.cap.id for m in d.matches]), (ACT, ["body:follow"]))
            self.assertEqual(brain.decide("别跟了。").kind, STOP)
        for text in ("他跟着我", "你会跟着我吗", "别跟着我"):
            with self.subTest(text=text):
                self.assertEqual(self.brain().decide(text).kind, SLOW)

    def test_risky_unknown_or_incomplete_ones_go_to_the_planner(self):
        for text, why in (("跳一下", "risk"), ("去厨房", "catalog"), ("走一段", "args")):
            with self.subTest(text=text):
                d = self.brain().decide(text)
                self.assertEqual((d.kind, d.reason.partition("：")[0]), (SLOW, why))

    def test_table_rows_are_checked(self):
        for phrase, target in (("跟着我", "body:follow"), ("别跟了", "stop"), ("停止跟随", "stop"), ("取消", "stop")):
            self.assertEqual(phrase_problem(phrase, target), "")
        for phrase in ("往前走", "往左走一米", "赶快停下", "停止跟随", "退下"):
            self.assertIn("本来就是", phrase_problem(phrase, "body:follow"))
        self.assertIn("本来就是", phrase_problem("坐下", "stop"))
        self.assertIn("非空", phrase_problem("。", "stop"))
        for target in ("follow", "body:", "body: ", "", 3):
            self.assertIn("能力 id", phrase_problem("跟着我", target))


class BaselineOnCommandsTest(unittest.TestCase):
    """固定的 43 句（里面都是本仓库自己的句子，不引用别的仓库）：规则和语法必须都认得出。"""

    ACT_SENTENCES = (
        "往前走", "向前走两步", "前进", "往前走一米", "再往前一点",
        "后退", "往后退一点", "退后两米", "倒退几步",
        "左转", "向左转", "往左边转一下", "左转三十度",
        "右转", "向右转九十度", "往右转一点",
        "转身", "向后转", "掉头", "转过去",
        "往左挪一点", "向左平移", "往左边靠一点",
        "往右挪", "向右平移半米", "往右边靠一靠",
        "站起来", "起立", "起来吧", "坐下", "坐好", "趴下", "卧倒",
        "打个招呼", "挥挥手", "跟大家打个招呼",
        "麻烦你往前走一点好吗", "能不能帮我转个身", "小进，往左转", "嗯那个你往后退一下", "请坐下",
        "往左走两米", "往右走一米五",
    )

    STOP_SENTENCES = ("停", "停下", "停一下", "站住", "别动", "不要动", "停下来", "别走了")

    SLOW_SENTENCES = (
        "蹲下",
        "比个心", "比心", "跳个舞", "来段舞蹈", "过来", "来我这儿", "到我这边来",
        "你可以给我比个心吗",
        "你叫什么名字", "今天天气怎么样", "你好", "你是谁", "现在几点了", "讲个笑话", "谢谢你", "你看到了什么",
        "你会跳舞吗", "你能转圈吗", "你可以坐下吗？我只是问问",
        "先不要动", "别往前走", "不用转身", "先不要移动，告诉我现在几点了", "你不用坐下", "等会儿再跳舞",
        "如果有人来了你就招手", "要是我说停你就停下", "一会儿我叫你的时候你再过来",
        "先往前走再左转", "先后退一点然后坐下", "站起来然后跟大家打个招呼", "先转身，再往前走两米",
        "右转，然后往前走，接着比个心", "先坐下再趴下", "往左挪一点然后停下", "先跳个舞再比个心",
        "等我说开始你再往前走", "我刚才坐下了", "他说要往后退", "小狗趴下的样子好可爱", "视频里那只狗在挥手",
        "前面路口右转就到了",
    )

    def setUp(self):
        self.brain = make_brain()

    def test_commands_are_executed(self):
        for text in self.ACT_SENTENCES:
            with self.subTest(text=text):
                d = self.brain.decide(text)
                self.assertEqual(d.kind, ACT, d.reason)

    def test_stop_words_stop(self):
        for text in self.STOP_SENTENCES:
            with self.subTest(text=text):
                self.assertEqual(self.brain.decide(text).kind, STOP, text)

    def test_narration_does_not_block_a_stop(self):
        # 转述那条不拦叫停：误停的代价比漏停小
        for text in ("刚才那样不对，停下", "刚刚说了让你停下"):
            with self.subTest(text=text):
                self.assertEqual(self.brain.decide(text).kind, STOP, text)

    def test_everything_else_goes_slow(self):
        for text in self.SLOW_SENTENCES:
            with self.subTest(text=text):
                self.assertEqual(self.brain.decide(text).kind, SLOW)


if __name__ == "__main__":
    unittest.main()
