"""生成本目录的架构图：python3 draw.py（只用标准库）。

风格：总图分层堆叠，位置表达关系，尽量不画连线。上下相邻的层通过中间的契约条连接，同一列是同一条通路。
大脑内部也分层，层里放模块；只给仲裁器的几条关系画线（先问快脑、交慢脑、要做的动作、记录和查询）。
改图就改下面的坐标和文字，改完重新生成 SVG，两者一起提交。
"""

from pathlib import Path

FONT = "PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, Microsoft YaHei, sans-serif"
HERE = Path(__file__).resolve().parent

# 配色：外界 / 组件 / 插件 / 契约 / 大脑 / runtime
SAND = ("#fffaf0", "#f1e3c4", "#ecd9b0")
GRAY = ("#f6f7f9", "#dde1e7", "#cfd6e0")
GREEN = ("#eef8ef", "#c9e6cc", "#9fd3a6")
RED = ("#fde8e8", "#efb5b5", "#9b2c2c")
BLUE = ("#eaf2ff", "#bcd3f5", "#8fb3e8")
PURPLE = ("#f4effb", "#d9c9ef", "#c4aee6")
INK, MUTED = "#1f2937", "#6b7280"
# 大脑内部图的连线：唤醒即停 / 快脑 / 慢脑 / 动作出口 / 其他消息
STOP, FAST, SLOW, MAIN, AUX = "#d14343", "#2f9e5b", "#3b73c4", "#4b5563", "#9aa4b2"
INPUT = "#b7791f"  # 感官入口


class SVG:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.items = [f'<rect width="{w}" height="{h}" fill="#fbfcfe"/>']
        self.heads = []  # flow() 用到的箭头颜色，save() 给每种颜色生成一个 marker

    def rect(self, x, y, w, h, fill="#fff", stroke=GRAY[2], rx=10, sw=1.2, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.items.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" '
            f'stroke-width="{sw}"{d}/>'
        )

    def text(self, x, y, t, size=14, color=INK, weight="normal", anchor="middle"):
        self.items.append(
            f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}" fill="{color}" '
            f'font-weight="{weight}" text-anchor="{anchor}" dominant-baseline="central">{t}</text>'
        )

    def box(
        self,
        x,
        y,
        w,
        h,
        title,
        sub=(),
        fill="#fff",
        stroke=GRAY[2],
        tc=INK,
        sc=MUTED,
        dash=None,
        ts=15,
        ss=12,
        rx=10,
        sw=1.2,
    ):
        self.rect(x, y, w, h, fill, stroke, rx, sw, dash)
        sub = [sub] if isinstance(sub, str) else list(sub)
        top = y + h / 2 - (ts + len(sub) * (ss + 5)) / 2
        self.text(x + w / 2, top + ts / 2, title, ts, tc, "600")
        for i, line in enumerate(sub):
            self.text(x + w / 2, top + ts + 5 + i * (ss + 5) + ss / 2, line, ss, sc)

    def pill(self, x, y, w, t, palette=SAND, size=14, h=36, dash=None, bold=False):
        self.rect(
            x,
            y,
            w,
            h,
            palette[0] if palette is RED else "#fff",
            palette[2] if palette is not RED else palette[1],
            h / 2,
            1.2,
            dash,
        )
        self.text(
            x + w / 2,
            y + h / 2,
            t,
            size,
            palette[2] if palette is RED else INK,
            "600" if bold or palette is RED else "normal",
        )

    def arrow(self, x1, y1, x2, y2, color="#9aa4b2", sw=1.6, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.items.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{sw}"{d} '
            'marker-end="url(#arrow)"/>'
        )

    def line(self, x1, y1, x2, y2, color="#c3cad5", sw=2):
        self.items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{sw}"/>')

    def flow(self, points, color, sw=2, dash=None):
        """折线箭头，箭头和线同色。"""
        if color not in self.heads:
            self.heads.append(color)
        d = f' stroke-dasharray="{dash}"' if dash else ""
        path = " L ".join(f"{x} {y}" for x, y in points)
        self.items.append(
            f'<path d="M {path}" fill="none" stroke="{color}" stroke-width="{sw}"{d} stroke-linejoin="round" '
            f'marker-end="url(#head-{color[1:]})"/>'
        )

    def band(self, x, y, w, h, name, palette):
        self.rect(x, y, w, h, palette[0], palette[1], 14)
        self.text(x + 62, y + h / 2, name, 14, "#374151", "600")

    def bracket(self, x, y1, y2, t):
        self.line(x, y1, x, y2)
        self.line(x - 6, y1, x, y1)
        self.line(x - 6, y2, x, y2)
        self.text(x + 12, (y1 + y2) / 2, t, 12, MUTED, anchor="start")

    def save(self, name):
        heads = "".join(
            f'<marker id="head-{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" '
            f'orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
            for c in self.heads
        )
        defs = (
            '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            'orient="auto">'
            f'<path d="M0,0 L10,5 L0,10 z" fill="#9aa4b2"/></marker>{heads}</defs>'
        )
        body = "".join(self.items)
        (HERE / name).write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" viewBox="0 0 '
            f'{self.w} {self.h}">{defs}{body}</svg>\n',
            encoding="utf-8",
        )
        print(name)


def overview():
    """一台机器人上的组成：外界 → 已有组件 → 插件 → 大脑 → runtime → 硬件。"""
    s = SVG(1340, 1068)
    left, right = 20, 1190  # 层的左右边界；右边放归属括号
    col = [
        (150, 180),
        (340, 180),
        (530, 170),
        (710, 160),
        (880, 150),
        (1040, 150),
    ]  # 语音、视觉、显示、工具、判断、慢脑

    def x(i):
        return col[i][0]

    def w(i):
        return col[i][1]

    span = right - left
    s.text(s.w / 2, 38, "Omni Agent 架构：一台机器人上的组成", 22, "#111827", "700")

    y = 70
    s.band(left, y, span, 64, "外界", SAND)
    for i, t in [(0, "用户"), (1, "相机"), (2, "屏幕"), (3, "灯、家居"), (5, "云端 LLM / VLM")]:
        s.pill(x(i) + 12, y + 14, w(i) - 24, t)

    y = 150
    s.band(left, y, span, 92, "已有组件", GRAY)
    s.box(x(0) + 8, y + 12, w(0) - 16, 68, "VoiceKit 等语音前端", ["唤醒 · 识别 · 播报"])
    s.box(x(1) + 8, y + 12, w(1) - 16, 68, "取图 · 感知服务", ["ROS · V4L2 · MCP", "检测 · 人脸 · VLM"])
    s.box(x(2) + 8, y + 12, w(2) - 16, 68, "屏幕提供方", ["厂商显示 SDK"])
    s.box(x(3) + 8, y + 12, w(3) - 16, 68, "MCP 服务", ["灯 · 家居 · 查询"])
    s.box(x(4) + 8, y + 12, w(4) - 16, 68, "Intent 引擎", ["判断模型"])

    y = 258
    s.band(left, y, span, 84, "plugins/", GREEN)
    s.box(x(0) + 8, y + 12, w(0) - 16, 60, "voicekit · direct", ["直连语音服务"], "#fff", GREEN[2])
    s.box(x(1) + 8, y + 12, w(1) - 16, 60, "vision（待接）", ["持续感知"], "#fff", GREEN[2], dash="5 4")
    s.box(x(2) + 8, y + 12, w(2) - 16, 60, "display（待接）", ["屏幕 · 表情"], "#fff", GREEN[2], dash="5 4")
    s.box(x(3) + 8, y + 12, w(3) - 16, 60, "mcp（待接）", ["非运动工具"], "#fff", GREEN[2], dash="5 4")
    s.box(x(4) + 8, y + 12, w(4) - 16, 60, "intent · direct", ["独立进程或直连"], "#fff", GREEN[2], dash="5 4")

    y = 356
    s.pill(x(0), y, x(2) + w(2) - x(0), "感官契约 · 耳朵 · 嘴 · 眼睛 · 显示", RED, 13, 32)
    s.pill(x(3) + 8, y, w(3) - 16, "MCP 消息（待定）", RED, 13, 32, dash="5 4")
    s.pill(x(4) + 8, y, w(4) - 16, "判断服务（可选）", RED, 13, 32)
    s.pill(x(5) + 8, y, w(5) - 16, "OpenAI 兼容接口", RED, 13, 32)

    y = 402
    s.band(left, y, span, 168, "robot_brain/", BLUE)
    s.rect(x(0) + 8, y + 14, x(4) + w(4) - x(0) - 16, 140, "#fff", BLUE[2], 12, 1.6)
    s.text(x(0) + 28, y + 36, "brain-core", 15, "#1e3a8a", "700", "start")
    steps = [
        ("感官端口", "收发"),
        ("仲裁器", "唯一决策点"),
        ("快脑", "规则 · 关键字 · 门限"),
        ("限权", "来源 × 风险"),
        ("执行器", "唯一动作出口"),
    ]
    for i, (t, sub) in enumerate(steps):
        bx = x(0) + 28 + i * 168
        s.box(bx, y + 58, 146, 54, t, [sub], "#f3f7ff", BLUE[1], ts=14, ss=11)
        if i:
            s.arrow(bx - 19, y + 85, bx - 4, y + 85)
    s.text(x(0) + 28, y + 136, "另有：能力目录 · 记忆 · 任务记录 · 表达 · 运维", 12, "#4b5563", anchor="start")
    s.box(
        x(5) + 8,
        y + 14,
        w(5) - 16,
        140,
        "brain-planner",
        ["慢脑：多步编排", "工具循环 · 步数上限", "只提议，不碰机器人", "记忆经核心查"],
        "#fff",
        BLUE[2],
        sw=1.6,
    )

    y = 584
    s.pill(x(0), y, x(4) + w(4) - x(0), "本体契约 body/1 · 租约 · 能力 · 动作 · 停止 · 取图", RED, 13, 32)
    s.pill(x(5) + 8, y, w(5) - 16, "安全标准", RED, 13, 32)

    y = 630
    s.band(left, y, span, 128, "独立 runtime", PURPLE)
    for i, t in enumerate(["go2", "g1", "linglong"]):
        s.pill(x(0) + 8 + i * 120, y + 16, 104, t, PURPLE)
    s.text(x(3) + 8, y + 34, "适配本体、执行安全检查，控制算法由功能节点提供", 12, MUTED, anchor="start")
    for i, (t, sub) in enumerate(
        [
            ("api", "实现 body/1"),
            ("adapters", "调功能节点"),
            ("safety", "闸门 · 唯一出口"),
            ("driver", "到机器人的最后一跳"),
        ]
    ):
        bx = x(0) + 8 + i * 190
        s.box(bx, y + 66, 160, 50, t, [sub], RED[0] if t == "safety" else "#fff", PURPLE[2], ts=14, ss=11)
        if i:
            s.arrow(bx - 28, y + 91, bx - 4, y + 91, "#b49ad8")
    s.text(x(5) + w(5) / 2, y + 74, "按接口共用 runtime", 12, MUTED)
    s.text(x(5) + w(5) / 2, y + 94, "安全全部自己实现", 12, MUTED)

    y = 774
    s.band(left, y, span, 92, "功能节点", GRAY)
    nodes = [
        ("运控", ["步态 · 姿态 · 技能"]),
        ("导航 · 定位", ["规划器 · 地图"]),
        ("VLN", ["看着走"]),
        ("VLA", ["看着做 · 手臂"]),
        ("WAM", ["世界动作模型"]),
    ]
    for i, (t, sub) in enumerate(nodes):
        s.box(x(0) + 8 + i * 150, y + 14, 136, 64, t, sub, "#fff", GRAY[2], ts=14, ss=11)
    s.box(
        x(5) - 120,
        y + 14,
        w(5) + 112,
        64,
        "ROS / WebSocket",
        ["运动输出改道回 runtime 闸门", "才到机器人（N-1）"],
        "#fde8e8",
        RED[1],
        RED[2],
        "#b45b5b",
        ts=13,
        ss=11,
    )

    y = 882
    s.band(left, y, span, 64, "硬件", SAND)
    s.pill(x(0) + 8, y + 14, 420, "机器人硬件")
    s.pill(x(3) - 40, y + 14, 380, "遥控器 · 硬件急停（停止源，不经大脑）", RED, 13)

    y = 962
    s.rect(left, y, span, 48, "#fff", GRAY[2], 14, 1.2, "5 4")
    s.text(left + 62, y + 24, "deploy/", 14, "#374151", "600")
    s.text(
        x(0),
        y + 24,
        "按配置选择插件和 runtime · 检查停止源与语音配置 · 生成各进程的参数",
        12.5,
        "#4b5563",
        anchor="start",
    )

    s.bracket(right + 26, 150, 242, "不在本仓库")
    s.bracket(right + 26, 258, 616, "本仓库")
    s.bracket(right + 26, 630, 758, "独立仓库")
    s.bracket(right + 26, 774, 866, "各负责人仓库")
    s.bracket(right + 26, 962, 1010, "本仓库")
    s.text(
        s.w / 2,
        1038,
        "红色条是 contracts/ 定的契约，上下相邻的层只通过它连接；同一列是同一条通路（语音、视觉、显示、工具、"
        "判断、慢脑）；虚线是未定、可选或只留了位置",
        12,
        MUTED,
    )
    s.save("overview.svg")


def core():
    """大脑内部：慢脑进程在上；核心进程里仲裁器决策，四周的连接只收发；下面是契约和核心外的组件；右侧是唤醒即停。

    列和总图一样表达通路：快脑和判断一列，感官一列，执行器在 MCP 和本体上方。
    """
    s = SVG(1340, 930)
    left = 20
    s.text(s.w / 2, 34, "大脑内部：仲裁器是唯一决策点，执行器是唯一动作出口，连接只收发", 22, "#111827", "700")
    c1, c2, c3, c4, end = 150, 410, 680, 980, 1160  # 判断 · 感官 · 动作 · 本体 四列的左边界
    PORT = ("#eef2f7", "#aab4c3")  # 连接模块：只收发，不做决定

    def port(x, y, w, title, sub, dash=None):
        s.box(x, y, w, 50, title, [sub], PORT[0], PORT[1], ts=13.5, ss=11, sw=1.4, dash=dash)

    # brain-planner
    s.band(left, 60, 1300, 90, "brain-planner", BLUE)
    s.text(82, 125, "慢脑进程", 11, MUTED)
    s.pill(c1, 87, 220, "云端 LLM / VLM", SAND, 13, 36)
    s.arrow(c3 - 4, 105, c1 + 224, 105)
    s.box(
        c3,
        74,
        270,
        62,
        "慢脑 S2",
        ["工具循环：理解 → 规划 → 每一步向核心提议", "碰不到机器人"],
        "#fff",
        BLUE[2],
        ts=15,
        ss=11.5,
        sw=1.6,
    )
    s.box(
        c4, 74, 180, 62, "会话上下文", ["收到的都记下，含快脑做的", "只追加，太长做摘要"], "#fff", BLUE[1], ts=14, ss=11
    )

    # brain-core
    s.rect(left, 185, 1145, 530, BLUE[0], BLUE[1], 14)
    s.text(82, 300, "brain-core", 14, "#1e3a8a", "700")
    s.text(82, 318, "核心进程", 11, MUTED)
    s.text(82, 334, "不做阻塞 IO", 11, MUTED)

    # 上边：状态、慢脑连接、条件触发
    s.rect(c1, 204, 500, 82, "#f3f7ff", BLUE[1])
    s.text(c1 + 12, 218, "状态：只有核心写", 12, "#374151", "600", "start")
    for x, t, sub, dash in [
        (c1 + 10, "任务记录", ["谁做了什么、结果如何", "快脑、慢脑做的都记"], None),
        (c1 + 186, "记忆", ["做过的 · 听到说过的，跨重启", "看到的待接 · 慢脑经仲裁器查"], None),
        (c1 + 358, "运维（待接）", ["运行记录", "启动前校验"], "5 4"),
    ]:
        s.box(
            x,
            226,
            160 if x != c1 + 358 else 132,
            54,
            t,
            sub,
            "#fff",
            BLUE[2] if dash is None else BLUE[1],
            ts=13,
            ss=10.5,
            dash=dash,
        )
    s.flow([(c1 + 170, 253), (c1 + 182, 253)], AUX)
    port(c3, 228, 270, "慢脑连接", "和慢脑进程收发，只传不判")
    s.box(c4, 228, end - c4, 50, "条件触发（待接）", ["用户设的条件到了"], "#fff", BLUE[1], ts=13.5, ss=11, dash="5 4")
    s.flow([(780, 228), (780, 140)], SLOW)
    s.flow([(780, 314), (780, 282)], SLOW)
    s.text(772, 160, "交慢脑：原话 + 它还不知道的事（含快脑做的）", 11.5, SLOW, anchor="end")
    s.text(772, 176, "从记忆按游标取 · 动作结果", 11.5, SLOW, anchor="end")
    s.flow([(850, 140), (850, 224)], SLOW)
    s.flow([(850, 278), (850, 314)], SLOW)
    s.text(858, 168, "提议 · 查询 · 说话", 12, SLOW, anchor="start")
    s.flow([(430, 314), (430, 300), (230, 300), (230, 284)], AUX)
    s.text(330, 311, "记下谁做了什么", 11, MUTED)
    s.flow([(470, 314), (470, 284)], AUX)
    s.text(478, 300, "查询", 11, MUTED, anchor="start")
    s.flow([(1070, 278), (1070, 340), (954, 340)], AUX, dash="5 4")

    # 决策
    s.box(
        c2,
        318,
        c3 + 270 - c2,
        90,
        "仲裁器",
        ["唯一决策点：所有输入先进它的收件箱，唤醒插到最前", "先问快脑，没把握才交慢脑；慢脑的提议收不收也由它定"],
        "#fff6e0",
        SAND[2],
        ts=18,
        ss=12,
        sw=2,
    )
    s.box(
        c1,
        328,
        200,
        70,
        "快脑 S1",
        ["本地、快，只做有限的几个动作", "有把握就做，没把握交慢脑", "不读写记忆，做了什么由仲裁器记"],
        "#f4fbf5",
        GREEN[2],
        ts=14.5,
        ss=10.5,
        sw=1.6,
    )
    s.flow([(c2 - 4, 346), (c1 + 204, 346)], FAST)
    s.text((c1 + 200 + c2) / 2, 336, "先问", 11, FAST)
    s.flow([(c1 + 200, 380), (c2 - 4, 380)], FAST)
    s.text((c1 + 200 + c2) / 2, 392, "回答", 11, FAST)

    # 约束
    s.box(
        c3,
        436,
        270,
        60,
        "限权",
        ["按来源和风险：执行 · 先问用户 · 拒绝", "快脑、慢脑要做的动作都过这里"],
        "#fff",
        BLUE[2],
        ts=15,
        ss=11,
        sw=1.6,
    )
    s.box(
        c4, 436, end - c4, 60, "能力目录", ["机器人能做什么", "本体、感官、MCP 报上来的"], "#fff", BLUE[1], ts=14, ss=11
    )
    s.flow([(815, 408), (815, 432)], MAIN)
    s.text(823, 420, "要做的动作", 11, MAIN, anchor="start")

    # 出口
    s.box(c2 + 60, 524, 180, 60, "表达", ["说话 · 显示", "先说再动"], "#fff", BLUE[2], ts=15, ss=11, sw=1.6)
    s.box(
        c3,
        524,
        end - c3,
        60,
        "执行器",
        ["唯一动作出口：只有它碰本体和 MCP", "一次一个运动 · 取消要确认 · 核验效果"],
        "#fff",
        BLUE[2],
        ts=16,
        ss=11.5,
        sw=1.6,
    )
    s.flow([(815, 496), (815, 520)], MAIN)
    s.flow([(c2 + 150, 408), (c2 + 150, 520)], AUX)
    s.text(c2 + 158, 466, "说话", 11, MUTED, anchor="start")
    s.flow([(965, 524), (965, 380), (954, 380)], AUX)
    s.text(973, 392, "动作结果", 11, MUTED, anchor="start")

    # 下边：连接
    s.rect(c1, 604, end - c1, 96, "#f8fafc", PORT[1])
    s.text(c1 + 112, 620, "连接：只收发，不做决定", 12, "#374151", "600", "start")
    port(c1 + 10, 640, 190, "判断连接", "问判断服务（可选）", "5 4")
    s.box(
        c2,
        640,
        240,
        50,
        "感官端口（感官入口）",
        ["进：耳朵 · 眼睛 · 文字　出：嘴 · 显示"],
        "#fffaf0",
        INPUT,
        ts=13.5,
        ss=11,
        sw=1.8,
    )
    port(c3, 640, 270, "MCP（待接）", "灯 · 家居等工具", "5 4")
    port(c4, 640, end - c4 - 10, "本体连接", "主连接 · 停止连接 · 续租")
    s.flow([(250, 398), (250, 636)], FAST, dash="5 4")
    s.flow([(c2 + 12, 640), (c2 + 12, 412)], STOP, 2.2)
    s.flow([(c2 + 36, 640), (c2 + 36, 412)], INPUT, 2.2)
    s.text(c2 + 4, 462, "唤醒：插到最前", 12, STOP, "600", "end")
    s.text(c2 + 4, 484, "听到的话（语音或文字）", 12, INPUT, "600", "end")
    s.text(c2 + 4, 502, "收音存活 · 看到的（待接）", 11, INPUT, anchor="end")
    s.flow([(c2 + 150, 584), (c2 + 150, 636)], AUX)
    s.flow([(815, 584), (815, 636)], AUX, dash="5 4")
    s.flow([(1065, 584), (1065, 636)], MAIN)

    # 契约和核心外
    s.pill(c1, 730, 210, "judge/1（可选）", RED, 13, 32, dash="5 4")
    s.pill(c2, 730, 240, "感官契约", RED, 13, 32)
    s.pill(c3, 730, 270, "MCP 消息（待定）", RED, 13, 32, dash="5 4")
    s.pill(c4, 730, end - c4, "本体契约 body/1", RED, 13, 32)
    s.band(left, 778, 1145, 80, "核心外", GRAY)
    s.box(c1, 790, 210, 56, "判断服务（可选）", ["给快脑出主意，只回答"], ts=14, ss=11, dash="5 4")
    s.box(c2, 790, 240, 56, "感官提供方", ["语音前端 · 显示 · 相机"], ts=14, ss=11)
    s.box(c3, 790, 270, 56, "MCP 工具（待接）", ["灯 · 家居"], ts=14, ss=11, dash="5 4")
    s.box(c4, 790, end - c4, 56, "runtime", ["本体：租约 · 动作 · 停止"], ts=14, ss=11)

    # 唤醒即停：右侧一条
    sx, sw = 1185, 135
    s.rect(sx, 185, sw, 673, RED[0], RED[1], 14, 1.4)
    s.text(sx + sw / 2, 214, "唤醒即停", 16, RED[2], "700")
    lines = [
        "听到唤醒词",
        "或按下按键",
        "↓",
        "仲裁器最先处理",
        "取消规划和说话",
        "↓",
        "执行器取消动作",
        "不经快脑、慢脑",
        "也不经限权",
        "↓",
        "没停下就让",
        "runtime 急停",
        "（锁存）",
        "",
        "最后的兜底：",
        "遥控、硬件急停",
        "不经大脑",
    ]
    for i, t in enumerate(lines):
        s.text(sx + sw / 2, 260 + i * 26, t, 12.5, RED[2] if t != "↓" else RED[1], "600" if t == "↓" else "normal")

    s.text(
        s.w / 2,
        884,
        "原则：单一决策点（仲裁器）· 单一动作出口（执行器）· 连接只收发 · 快脑、慢脑都只提议 · "
        "状态只有核心写 · 核心不做阻塞 IO",
        12,
        "#374151",
    )
    s.text(
        s.w / 2,
        908,
        "灰框是连接模块，橙框的感官端口是感官入口；虚线是可选或待接；红色条是 contracts/ 定的契约；"
        "同一列是同一条通路（判断、感官、动作、本体）",
        12,
        MUTED,
    )
    s.save("core.svg")


if __name__ == "__main__":
    overview()
    core()
